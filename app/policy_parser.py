"""Policy XML to a `PolicyDocument`.

Named values, fragments and section rules, and the table from element name to
parser. An element's own parser lives beside its policy.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from typing import Any
from xml.etree.ElementTree import Element

from defusedxml import ElementTree
from fastapi import HTTPException

from app.apim_expr import is_apim_expression
from app.config import GatewayConfig
from app.named_values import resolve_named_values_in_text, validate_named_value_references
from app.policy_access import _parse_check_header, _parse_cors, _parse_ip_filter
from app.policy_attributes import undeclared_attribute_refusal, undeclared_child_refusal
from app.policy_authentication import (
    _parse_authentication_basic,
    _parse_authentication_certificate,
    _parse_authentication_managed_identity,
)
from app.policy_cache import (
    _parse_cache_lookup,
    _parse_cache_lookup_value,
    _parse_cache_remove_value,
    _parse_cache_store,
    _parse_cache_store_value,
)
from app.policy_callouts import ForwardRequest, _parse_forward_request, _parse_send_request, _parse_set_backend_service
from app.policy_catalogue import CATALOGUE, policy_element
from app.policy_errors import element_name
from app.policy_expr_types import element_type_error
from app.policy_flow import _CONCURRENCY_MAX, WAIT_CHILDREN, Choose, LimitConcurrency, Retry, Wait, _iter_policy_nodes
from app.policy_jwt import _parse_validate_azure_ad_token, _parse_validate_jwt
from app.policy_llm import _parse_emit_metric, _parse_llm_emit_token_metric, _parse_llm_token_limit
from app.policy_model import (
    BooleanConstant,
    Condition,
    ExpressionCondition,
    NoOp,
    PolicyDocument,
    PolicyNode,
    _annotate_policy_node,
    parse_condition,
)
from app.policy_rawxml import parse_policy_xml
from app.policy_response import MockResponse, ReturnResponse, _parse_mock_response, _parse_return_response
from app.policy_rewrite import (
    _parse_rewrite_uri,
    _parse_set_body,
    _parse_set_header,
    _parse_set_query_parameter,
    _parse_set_variable,
)
from app.policy_throttling import _parse_quota, _parse_quota_by_key, _parse_rate_limit, _parse_rate_limit_by_key
from app.policy_validation import (
    _parse_validate_content,
    _parse_validate_headers,
    _parse_validate_parameters,
    _parse_validate_status_code,
)
from app.policy_values import _reject_unknown_attributes


def _resolve_policy_tree_named_values(root: Element, config: GatewayConfig) -> None:
    """Apply APIM named values to every policy attribute and text node."""
    for element in root.iter():
        element.attrib.update(
            {name: resolve_named_values_in_text(value, config) for name, value in element.attrib.items()}
        )
        if element.text is not None:
            element.text = resolve_named_values_in_text(element.text, config)
        if element.tail is not None:
            element.tail = resolve_named_values_in_text(element.tail, config)


def _parse_choose(
    el: Element,
    *,
    policy_fragments: dict[str, str],
    section_name: str,
    seen_fragments: set[str],
    path: str,
    path_component: str,
    in_fragment: bool,
) -> Choose:
    when_elements = el.findall("when")
    if not when_elements:
        raise HTTPException(status_code=500, detail="choose requires at least one when")
    branches: list[tuple[Condition, list[PolicyNode]]] = []
    choose_path = path or path_component
    for index, when in enumerate(when_elements, start=1):
        cond = parse_condition(when.attrib.get("condition"))
        steps = _parse_children(
            list(when),
            policy_fragments=policy_fragments,
            section_name=section_name,
            seen_fragments=set(seen_fragments),
            allow_base=False,
            path_prefix=f"{choose_path}\\when[{index}]",
            in_fragment=in_fragment,
        )
        branches.append((cond, steps))
    if len(el.findall("otherwise")) > 1:
        raise HTTPException(status_code=500, detail="choose allows only one otherwise")
    otherwise_el = el.find("otherwise")
    otherwise_steps = (
        _parse_children(
            list(otherwise_el),
            policy_fragments=policy_fragments,
            section_name=section_name,
            seen_fragments=set(seen_fragments),
            allow_base=False,
            path_prefix=f"{choose_path}\\otherwise[1]",
            in_fragment=in_fragment,
        )
        if otherwise_el is not None
        else []
    )
    return Choose(branches=branches, otherwise=otherwise_steps)


def _parse_retry_condition(raw: str | None) -> Condition:
    raw_condition = (raw or "").strip()
    if not raw_condition:
        raise HTTPException(status_code=500, detail="retry requires condition")
    if raw_condition.lower() in {"true", "false"}:
        return BooleanConstant(value=raw_condition.lower() == "true")
    if raw_condition.startswith("@"):
        return ExpressionCondition(expression=raw_condition)
    raise HTTPException(status_code=500, detail=f"Unsupported retry condition: {raw_condition}")


def _retry_wraps_forward(steps: list[PolicyNode]) -> bool:
    """Whether a retry contains forward-request, rejecting children the pipeline can't re-run."""
    nested = list(_iter_policy_nodes(steps))
    if not any(isinstance(node, ForwardRequest) for node in nested):
        return False
    # The pipeline re-runs these children after each forward. A response a
    # child returns at that point has no path back to the caller yet.
    if any(isinstance(node, ReturnResponse | MockResponse) for node in nested):
        raise HTTPException(
            status_code=500,
            detail="return-response inside a retry that wraps forward-request is not supported",
        )
    if any(isinstance(node, Retry) and node.wraps_forward for node in nested):
        raise HTTPException(status_code=500, detail="Only one retry may wrap forward-request")
    return True


def _parse_retry(
    el: Element,
    *,
    policy_fragments: dict[str, str],
    section_name: str,
    seen_fragments: set[str],
    path: str,
    in_fragment: bool,
) -> Retry:
    """Parse `<retry>`; condition, count and interval are required."""
    condition = _parse_retry_condition(el.attrib.get("condition"))
    for required in ("count", "interval"):
        if not (el.attrib.get(required) or "").strip():
            raise HTTPException(status_code=500, detail=f"retry requires {required}")
    steps = _parse_children(
        list(el),
        policy_fragments=policy_fragments,
        section_name=section_name,
        seen_fragments=set(seen_fragments),
        allow_base=False,
        path_prefix=path,
        in_fragment=in_fragment,
    )
    wraps_forward = _retry_wraps_forward(steps)
    return Retry(
        condition=condition,
        count=el.attrib["count"],
        interval=el.attrib["interval"],
        steps=steps,
        max_interval=el.attrib.get("max-interval"),
        delta=el.attrib.get("delta"),
        first_fast_retry=el.attrib.get("first-fast-retry"),
        wraps_forward=wraps_forward,
    )


def _parse_limit_concurrency(
    el: Element,
    *,
    policy_fragments: dict[str, str],
    section_name: str,
    seen_fragments: set[str],
    path: str,
    in_fragment: bool,
) -> LimitConcurrency:
    """Parse `<limit-concurrency key max-count>`; the children run while a slot is held."""
    for required in ("key", "max-count"):
        if not (el.attrib.get(required) or "").strip():
            raise HTTPException(status_code=500, detail=f"limit-concurrency requires {required}")
    max_count = el.attrib["max-count"].strip()
    if not max_count.startswith("@"):
        # As a live service refused max-count="0" at save (2026-12-11).
        if not max_count.isdigit() or not 1 <= int(max_count) <= _CONCURRENCY_MAX:
            raise HTTPException(
                status_code=500,
                detail=f"Error in element 'limit-concurrency': The field max-count must be between 1 and {_CONCURRENCY_MAX}.",
            )
    steps = _parse_children(
        list(el),
        policy_fragments=policy_fragments,
        section_name=section_name,
        seen_fragments=set(seen_fragments),
        allow_base=False,
        path_prefix=path,
        in_fragment=in_fragment,
    )
    return LimitConcurrency(key=el.attrib["key"], max_count=max_count, steps=steps)


def _wait_refusal(message: str) -> HTTPException:
    return HTTPException(status_code=500, detail=f"Error in element 'wait': {message}")


def _check_wait(el: Element) -> str:
    """The for attribute, after the checks a live gateway makes at save (2026-12-12)."""
    if "for" not in el.attrib:
        raise _wait_refusal("The required attribute 'for' is missing.")
    wait_for = el.attrib["for"]
    if not wait_for.strip().startswith("@") and wait_for not in {"all", "any"}:
        raise _wait_refusal(
            f"The 'for' attribute is invalid - The value '{wait_for}' is not within allowed values range."
        )
    expected = f"List of possible elements expected: '{', '.join(WAIT_CHILDREN)}'."
    children = [child for child in el if isinstance(child.tag, str)]
    if not children:
        raise _wait_refusal(f"The element 'wait' has incomplete content. {expected}")
    for child in children:
        if child.tag not in WAIT_CHILDREN:
            raise _wait_refusal(f"The element 'wait' has invalid child element '{child.tag}'. {expected}")
    return wait_for


def _parse_wait(
    el: Element,
    *,
    policy_fragments: dict[str, str],
    section_name: str,
    seen_fragments: set[str],
    path: str,
    in_fragment: bool,
) -> Wait:
    """Parse `<wait for="all|any">`, refusing what a live gateway refuses at save."""
    wait_for = _check_wait(el)
    steps = _parse_children(
        list(el),
        policy_fragments=policy_fragments,
        section_name=section_name,
        seen_fragments=set(seen_fragments),
        allow_base=False,
        path_prefix=path,
        in_fragment=in_fragment,
    )
    return Wait(steps=steps, wait_for=wait_for)


# Elements that wrap a list of child policies, and nothing else.
_WRAPPER_PARSERS: dict[str, Callable[..., PolicyNode]] = {
    "retry": _parse_retry,
    "limit-concurrency": _parse_limit_concurrency,
    "wait": _parse_wait,
}


def _fragment_elements(xml: str, *, section_name: str) -> list[Element]:
    try:
        root = parse_policy_xml(xml)
    except ElementTree.ParseError:
        try:
            root = parse_policy_xml(f"<fragment>{xml}</fragment>")
        except ElementTree.ParseError as exc:
            raise HTTPException(status_code=500, detail="Invalid policy fragment XML") from exc

    if root.tag == "policies" or root.tag in {"inbound", "backend", "outbound", "on-error"}:
        raise HTTPException(status_code=500, detail="policy fragment cannot contain policy sections")
    if root.tag == "fragment":
        if any(child.tag in {"inbound", "backend", "outbound", "on-error"} for child in root):
            raise HTTPException(status_code=500, detail="policy fragment cannot contain policy sections")
        return list(root)
    return [root]


def _expand_inspection_fragments(parent: Element, fragments: dict[str, str], config: GatewayConfig | None) -> None:
    children: list[Element] = []
    for child in list(parent):
        if child.tag == "include-fragment":
            fragment_id = child.attrib.get("fragment-id", "")
            if config is not None:
                fragment_id = resolve_named_values_in_text(fragment_id, config)
            fragment = fragments.get(fragment_id)
            if fragment is None:
                raise HTTPException(status_code=500, detail=f"Unknown policy fragment: {fragment_id}")
            children.extend(_fragment_elements(fragment, section_name=""))
        else:
            _expand_inspection_fragments(child, fragments, config)
            children.append(child)
    parent[:] = children


def expand_policy_fragments_xml(xml: str, fragments: dict[str, str], config: GatewayConfig | None = None) -> str:
    """Expand includes for Calculate effective policy after policy validation.

    Microsoft documents that this view displays included fragment content:
    https://learn.microsoft.com/en-us/azure/api-management/policy-fragments
    """
    root = parse_policy_xml(xml)
    _expand_inspection_fragments(root, fragments, config)
    return ElementTree.tostring(root, encoding="unicode")


def _parse_children(
    children: list[Element],
    *,
    policy_fragments: dict[str, str],
    section_name: str,
    seen_fragments: set[str],
    allow_base: bool = True,
    path_prefix: str = "",
    in_fragment: bool = False,
) -> list[PolicyNode]:
    out: list[PolicyNode] = []
    occurrences: dict[str, int] = {}
    totals = Counter(child.tag for child in children)
    for child in children:
        occurrences[child.tag] = occurrences.get(child.tag, 0) + 1
        # APIM's base marker controls the containing section; it is not a
        # policy statement that can be deferred inside choose branches.
        if child.tag == "base" and not allow_base:
            raise HTTPException(status_code=500, detail="base element is only allowed directly inside a policy section")
        if in_fragment and child.tag in {"base", "include-fragment"}:
            detail = "base" if child.tag == "base" else "another fragment"
            raise HTTPException(status_code=500, detail=f"policy fragment cannot contain {detail}")
        if child.tag == "include-fragment":
            out.extend(
                _parse_included_fragment(
                    child,
                    policy_fragments=policy_fragments,
                    section_name=section_name,
                    seen_fragments=seen_fragments,
                    allow_base=allow_base,
                    path_prefix=path_prefix,
                )
            )
            continue
        component = f"{child.tag}[{occurrences[child.tag]}]"
        path = f"{path_prefix}\\{component}" if path_prefix else ""
        node = _parse_node(
            child,
            policy_fragments=policy_fragments,
            section_name=section_name,
            seen_fragments=seen_fragments,
            path=path,
            path_component=component,
            in_fragment=in_fragment,
        )
        # LastError numbers an element from 1 when its parent holds more than one of its kind (a live gateway, 2026-12-11).
        object.__setattr__(node, "_policy_source", component if totals[child.tag] > 1 else child.tag)
        out.append(node)
    return out


def _parse_included_fragment(
    child: Element,
    *,
    policy_fragments: dict[str, str],
    section_name: str,
    seen_fragments: set[str],
    allow_base: bool,
    path_prefix: str,
) -> list[PolicyNode]:
    if not (child.attrib.get("fragment-id") or "").strip():
        raise HTTPException(status_code=500, detail="include-fragment requires fragment-id")
    _reject_unknown_attributes(child, {"fragment-id"}, "include-fragment")
    _refuse_bad_attributes(child)
    fragment_id = (child.attrib.get("fragment-id") or "").strip()
    if is_apim_expression(fragment_id):
        raise HTTPException(status_code=500, detail="include-fragment fragment-id does not allow expressions")
    if fragment_id in seen_fragments:
        raise HTTPException(status_code=500, detail=f"Circular policy fragment include: {fragment_id}")
    fragment_xml = policy_fragments.get(fragment_id)
    if fragment_xml is None:
        raise HTTPException(status_code=500, detail=f"Unknown policy fragment: {fragment_id}")
    return _parse_children(
        _fragment_elements(fragment_xml, section_name=section_name),
        policy_fragments=policy_fragments,
        section_name=section_name,
        seen_fragments=seen_fragments | {fragment_id},
        allow_base=allow_base,
        path_prefix=path_prefix,
        in_fragment=True,
    )


# Policy elements whose parser needs nothing but the element itself. Some Azure
# elements have two spellings (the vendor-neutral `llm-*` and the older
# `azure-openai-*`); both map to the same parser rather than to two nodes.
_ELEMENT_PARSERS: dict[str, Callable[[Element], PolicyNode]] = {
    "set-header": _parse_set_header,
    "authentication-basic": _parse_authentication_basic,
    "authentication-managed-identity": _parse_authentication_managed_identity,
    "authentication-certificate": _parse_authentication_certificate,
    "set-variable": _parse_set_variable,
    "set-query-parameter": _parse_set_query_parameter,
    "set-body": _parse_set_body,
    "rewrite-uri": _parse_rewrite_uri,
    "check-header": _parse_check_header,
    "ip-filter": _parse_ip_filter,
    "cors": _parse_cors,
    "rate-limit": _parse_rate_limit,
    "rate-limit-by-key": _parse_rate_limit_by_key,
    "quota": _parse_quota,
    "quota-by-key": _parse_quota_by_key,
    "llm-token-limit": _parse_llm_token_limit,
    "azure-openai-token-limit": _parse_llm_token_limit,
    "llm-emit-token-metric": _parse_llm_emit_token_metric,
    "azure-openai-emit-token-metric": _parse_llm_emit_token_metric,
    "emit-metric": _parse_emit_metric,
    "validate-content": _parse_validate_content,
    "validate-parameters": _parse_validate_parameters,
    "validate-headers": _parse_validate_headers,
    "validate-status-code": _parse_validate_status_code,
    "cache-lookup": _parse_cache_lookup,
    "cache-store": _parse_cache_store,
    "cache-lookup-value": _parse_cache_lookup_value,
    "cache-store-value": _parse_cache_store_value,
    "cache-remove-value": _parse_cache_remove_value,
    "return-response": _parse_return_response,
    "mock-response": _parse_mock_response,
    "validate-jwt": _parse_validate_jwt,
    "validate-azure-ad-token": _parse_validate_azure_ad_token,
    "set-backend-service": _parse_set_backend_service,
    "forward-request": _parse_forward_request,
    "send-request": _parse_send_request,
}


# Elements that carry no attributes worth reading.
_CONSTANT_ELEMENTS: dict[str, Callable[[], PolicyNode]] = {
    "base": NoOp,
}


def _refuse_bad_attributes(el: Element) -> None:
    """Fail the policy for an undeclared attribute or child, then for an expression of the wrong type, as Azure does."""
    problem = undeclared_attribute_refusal(el) or undeclared_child_refusal(el) or element_type_error(el)
    if problem:
        raise HTTPException(status_code=500, detail=problem)


def _wrong_section(tag: str, section_name: str) -> HTTPException:
    if tag == "forward-request":
        return HTTPException(status_code=500, detail="forward-request is only supported in the backend section")
    return HTTPException(status_code=500, detail=f"{tag} is not allowed in {section_name} section")


def _parse_node(
    el: Element,
    *,
    policy_fragments: dict[str, str],
    section_name: str,
    seen_fragments: set[str],
    path: str,
    path_component: str,
    in_fragment: bool,
) -> PolicyNode:
    """One policy element to one node.

    `choose`, `retry` and `limit-concurrency` are the only elements that contain
    other elements, so they are the only ones that need the fragment table and the
    recursion guard.
    """
    tag = el.tag
    catalogued = policy_element(tag)
    if catalogued is None:
        raise HTTPException(500, f"Unsupported policy element: {tag}")
    if section_name not in catalogued.sections:
        raise _wrong_section(tag, section_name)
    _refuse_bad_attributes(el)
    constant = _CONSTANT_ELEMENTS.get(tag)
    if constant is not None:
        return _annotate_policy_node(constant(), policy_id=el.attrib.get("id"), path=path)
    if tag == "choose":
        node = _parse_choose(
            el,
            policy_fragments=policy_fragments,
            section_name=section_name,
            seen_fragments=seen_fragments,
            path=path,
            path_component=path_component,
            in_fragment=in_fragment,
        )
        return _annotate_policy_node(node, policy_id=el.attrib.get("id"), path=path)
    wrapper = _WRAPPER_PARSERS.get(tag)
    if wrapper is not None:
        node = wrapper(
            el,
            policy_fragments=policy_fragments,
            section_name=section_name,
            seen_fragments=seen_fragments,
            path=path or path_component,
            in_fragment=in_fragment,
        )
        return _annotate_policy_node(node, policy_id=el.attrib.get("id"), path=path)
    parser = _ELEMENT_PARSERS.get(tag)
    if parser is None:
        return _parse_extension(el, path)

    return _annotate_policy_node(parser(el), policy_id=el.attrib.get("id"), path=path)


def _extension_parsers() -> tuple[Any, ...]:
    from app.diagnostic_logging import parse_trace_policy
    from app.policy_certificates import parse_certificate_policy
    from app.policy_content_safety import parse_content_safety_policy
    from app.policy_messaging import parse_messaging_policy
    from app.policy_semantic_cache import parse_semantic_cache_policy
    from app.policy_transforms import parse_transform_policy
    from app.policy_xml_json import parse_xml_json_policy

    return (
        parse_certificate_policy,
        parse_messaging_policy,
        parse_transform_policy,
        parse_xml_json_policy,
        parse_trace_policy,
        parse_content_safety_policy,
        parse_semantic_cache_policy,
    )


def _parse_extension(el, path):
    try:
        node = None
        for parser in _extension_parsers():
            node = parser(el)
            if node is not None:
                break
    except ValueError as exc:
        raise HTTPException(500, str(exc)) from exc
    if node is None:
        raise HTTPException(500, f"Unsupported policy element: {el.tag}")
    return _annotate_policy_node(node, policy_id=el.attrib.get("id"), path=path)


def _validate_section_structure(name: str, nodes: list[PolicyNode]) -> None:
    non_base = [node for node in nodes if not isinstance(node, NoOp)]
    if name == "backend" and len(non_base) > 1:
        raise HTTPException(status_code=500, detail="backend section allows only one policy element")
    counts = Counter(element_name(node) for node in _iter_policy_nodes(non_base))
    for element in CATALOGUE:
        if element.once_per_section and counts[element.name] > 1:
            raise HTTPException(status_code=500, detail=f"{element.name} can be used only once per section")


def _resolve_policy_fragment_named_values(policy_fragments: dict[str, str], config: GatewayConfig) -> dict[str, str]:
    resolved: dict[str, str] = {}
    for fragment_id, fragment_xml in policy_fragments.items():
        validate_named_value_references(fragment_xml, config)
        try:
            root = parse_policy_xml(fragment_xml)
        except ElementTree.ParseError:
            try:
                root = parse_policy_xml(f"<fragment>{fragment_xml}</fragment>")
            except ElementTree.ParseError:
                resolved[fragment_id] = fragment_xml
                continue
        _resolve_policy_tree_named_values(root, config)
        resolved[fragment_id] = ElementTree.tostring(root, encoding="unicode")
    return resolved


_SECTIONS = ("inbound", "backend", "outbound", "on-error")


def _check_sections(root: Element) -> None:
    """Refuse a section that is misspelt or written twice; the policies in it would never run."""
    seen: set[str] = set()
    for child in root:
        if child.tag not in _SECTIONS or child.tag in seen:
            problem = "is repeated" if child.tag in seen else "is not a policy section"
            raise HTTPException(status_code=500, detail=f"Policies XML element <{child.tag}> {problem}")
        seen.add(child.tag)


def parse_policies_xml(
    xml: str,
    *,
    policy_fragments: dict[str, str] | None = None,
    gateway_config: GatewayConfig | None = None,
) -> PolicyDocument:
    if gateway_config is not None:
        validate_named_value_references(xml, gateway_config)
        policy_fragments = _resolve_policy_fragment_named_values(policy_fragments or {}, gateway_config)
    try:
        root = parse_policy_xml(xml)
    except ElementTree.ParseError as exc:
        raise HTTPException(status_code=500, detail="Invalid policies XML") from exc
    if root.tag != "policies":
        raise HTTPException(status_code=500, detail="Policies XML must have <policies> root")
    _check_sections(root)
    if gateway_config is not None:
        _resolve_policy_tree_named_values(root, gateway_config)

    fragments = policy_fragments or {}
    sections_present: set[str] = set()

    def section(name: str) -> list[PolicyNode]:
        sec = root.find(name)
        if sec is None:
            return []
        sections_present.add(name)
        nodes = _parse_children(list(sec), policy_fragments=fragments, section_name=name, seen_fragments=set())
        _validate_section_structure(name, nodes)
        return nodes

    return PolicyDocument(
        inbound=section("inbound"),
        backend=section("backend"),
        outbound=section("outbound"),
        on_error=section("on-error"),
        sections_present=frozenset(sections_present),
        named_values_resolved=gateway_config is not None,
    )
