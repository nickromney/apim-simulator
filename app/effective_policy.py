"""Effective policy for a route and product.

Owns global → product → API → operation stacking and XML merge.
The policy engine in ``app.policy`` keeps parse and apply.
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any
from xml.etree import ElementTree as XmlTree

from defusedxml import ElementTree

from app.config import DEFAULT_GLOBAL_POLICY_XML, GatewayConfig, ProductConfig, RouteConfig
from app.policy_rawxml import parse_policy_xml
from app.workspaces import route_workspace

EMPTY_POLICY_XML = "<policies><inbound /><backend /><outbound /><on-error /></policies>"
POLICY_SECTION_NAMES = ("inbound", "backend", "outbound", "on-error")


def _parsed_policy_root(xml: str) -> Any:
    """Parse one policy document, retaining errors for the authoring boundary."""
    try:
        parsed = parse_policy_xml(xml)
    except ElementTree.ParseError as exc:
        raise ValueError("Invalid policies XML") from exc
    if parsed.tag != "policies":
        raise ValueError("Policies XML must have <policies> root")
    return parsed


def validate_policy_xml_syntax(xml: str) -> Any:
    """Reject malformed or wrongly rooted policy XML during config loading.

    Returns the parsed root so a caller that also needs the tree does not parse the text again.
    """
    return _parsed_policy_root(xml)


def _validate_direct_base(section: Any) -> None:
    """Reject a base nested below a policy section's immediate children."""
    for child in list(section):
        if child.tag == "base":
            continue
        if any(node.tag == "base" for node in child.iter()):
            raise ValueError("The base element is only allowed directly inside a policy section")


def _merge_section_children(parent: list[Any], source: Any | None) -> list[Any]:
    """Replace each direct base marker with the already-effective parent.

    An omitted section inherits the parent unchanged, as if it held base.
    """
    if source is None:
        return list(parent)

    _validate_direct_base(source)
    merged: list[Any] = []
    for child in list(source):
        if child.tag == "base":
            merged.extend(deepcopy(parent))
        else:
            merged.append(deepcopy(child))
    return merged


def _scope_section_source(roots: list[Any], section_name: str) -> Any | None:
    """Combine partial documents authored at one scope into one section."""
    source = XmlTree.Element(section_name)
    present = False
    for root in roots:
        section = root.find(section_name)
        if section is None:
            continue
        present = True
        for child in list(section):
            source.append(deepcopy(child))
    return source if present else None


def _merge_policy_scopes(scope_groups: list[list[str]]) -> str:
    root = XmlTree.Element("policies")
    sections = {name: XmlTree.SubElement(root, name) for name in POLICY_SECTION_NAMES}
    effective_sections = {name: [] for name in POLICY_SECTION_NAMES}

    for group in scope_groups:
        roots = [_parsed_policy_root(xml) for xml in group]
        for section_name in POLICY_SECTION_NAMES:
            effective_sections[section_name] = _merge_section_children(
                effective_sections[section_name], _scope_section_source(roots, section_name)
            )

    for section_name, children in effective_sections.items():
        for child in children:
            sections[section_name].append(child)

    return XmlTree.tostring(root, encoding="unicode")


def merge_policy_xml_documents(xml_documents: list[str]) -> str:
    """Merge documents as a broad-to-narrow policy scope stack."""
    documents = [item for item in xml_documents if item]
    if not documents:
        return EMPTY_POLICY_XML
    return _merge_policy_scopes([[xml] for xml in documents])


def effective_policy_xml(*groups: list[str] | None) -> str:
    scope_groups: list[list[str]] = []
    for group in groups:
        if not group:
            continue
        documents = [item for item in group if item]
        if documents:
            scope_groups.append(documents)
    if not scope_groups:
        return EMPTY_POLICY_XML
    return _merge_policy_scopes(scope_groups)


def policy_xml_documents_for_target(target: Any) -> list[str]:
    docs = list(getattr(target, "policies_xml_documents", []) or [])
    xml = getattr(target, "policies_xml", None)
    if xml:
        docs.append(xml)
    return docs


def _route_policy_scopes(cfg: GatewayConfig, route: RouteConfig) -> list[tuple[str, str]]:
    """Label a route's own documents as API or operation scope.

    An operation route carries its API's document (when there is one) followed
    by the operation's. Routes declared directly, outside the API catalogue,
    are labelled by route name.
    """
    documents = list(route.policies_xml_documents)
    if route.policies_xml:
        documents.append(route.policies_xml)
    api = cfg.apis.get(route.api_id or "")
    if api is None:
        return [(f"route:{route.name}", xml) for xml in documents]
    labelled: list[tuple[str, str]] = []
    api_pending = bool(api.policies_xml)
    for xml in documents:
        if api_pending and xml == api.policies_xml:
            labelled.append((f"api:{route.api_id}", xml))
            api_pending = False
        else:
            labelled.append((f"operation:{route.api_id}/{route.operation_id or ''}", xml))
    return labelled


def stacked_policy_scopes(
    cfg: GatewayConfig,
    route: RouteConfig,
    effective_product: ProductConfig | None,
    effective_product_id: str = "",
) -> list[tuple[str, str]]:
    """The global -> workspace -> product -> API -> operation documents, each with its scope label."""
    global_documents = [xml for xml in cfg.policies_xml_documents if xml]
    if cfg.policies_xml:
        global_documents.append(cfg.policies_xml)
    scoped: list[tuple[str, str]] = (
        [("global", xml) for xml in global_documents]
        if global_documents
        # APIM creates a global <forward-request /> by default. A config with
        # no global policy document therefore inherits this backend policy.
        else [("global", DEFAULT_GLOBAL_POLICY_XML)]
    )
    workspace_id = route_workspace(cfg, route)
    workspace = cfg.workspaces.get(workspace_id) if workspace_id else None
    if workspace is not None and workspace.policies_xml:
        # Workspace APIs run global -> workspace -> product -> API -> operation.
        # https://learn.microsoft.com/en-us/azure/api-management/workspaces-overview
        scoped.append((f"workspace:{workspace_id}", workspace.policies_xml))
    if effective_product is not None and effective_product.policies_xml:
        scoped.append((f"product:{effective_product_id}", effective_product.policies_xml))
    scoped.extend(_route_policy_scopes(cfg, route))
    return [(scope, xml) for scope, xml in scoped if xml]


def stacked_policy_xml_documents(
    cfg: GatewayConfig,
    route: RouteConfig,
    effective_product: ProductConfig | None,
) -> list[str]:
    return [xml for _, xml in stacked_policy_scopes(cfg, route, effective_product)]
