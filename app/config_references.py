"""Who refers to what in a gateway config.

`references` is the one walk over every field and policy attribute that names
another resource. Config load asks `validate_references` which targets are
missing; management deletes ask `referrers` who still uses a resource.

A new referring field or policy attribute is added here once.
"""

from __future__ import annotations

import os
from collections.abc import Collection, Iterable, Iterator
from dataclasses import dataclass
from typing import Any

from defusedxml import ElementTree

from app.config import (
    GatewayConfig,
    RouteConfig,
    _api_policy_xml_entries,
    _route_policy_xml_entries,
    _scope_policy_xml_entries,
)
from app.named_values import (
    NAMED_VALUE_PATTERN,
    _find_named_value,
    named_value_env_var,
    named_value_references,
    resolve_named_values_in_text,
)
from app.policy_catalogue import backend_attribute
from app.policy_rawxml import parse_policy_xml

# Kinds whose missing target stops a config from loading. The others (product,
# tag, group, user, api, api_version_set, global_schema) are tolerated at load, as
# before, and kept consistent by the management deletes. A schema-id that names no
# service-level schema may be one of the API's own.
ENFORCED_KINDS = ("policy_fragment", "backend", "named_value")


@dataclass(frozen=True)
class Reference:
    """`source` names `target`, a resource of `kind`."""

    source: str
    kind: str
    target: str


def _literal_id(value: str, cfg: GatewayConfig) -> str | None:
    """The resource ID a value names, or None when it is only known at run time."""
    value = value.strip()
    if not value or value.startswith(("@(", "@{")):
        return None
    match = NAMED_VALUE_PATTERN.fullmatch(value)
    if match is None:
        return None if "{{" in value else value
    identifier, entry = _find_named_value(cfg, match.group(1).strip())
    if entry is None:
        return None  # reported separately as an unknown named value
    override = os.environ.get(named_value_env_var(identifier))
    resolved = override if override is not None else entry.value
    return resolved.strip() if resolved else None  # key-vault values are not read at load


# What a policy text says about other resources is a function of the text alone: the elements it holds and
# the raw attribute values on them. Only turning those values into IDs reads the configuration (named values).
# Parsing is what costs, and a management write walks every document again, so the raw findings are kept per
# text. A tuple of str is immutable. The dict is cut back to the configuration's texts after each validation
# (forget_references_except), and emptied if it reaches its cap before then.
_ELEMENT_REFERENCES: dict[tuple[str, bool], tuple[tuple[str, str], ...] | None] = {}
_ELEMENT_REFERENCES_CAP = 16384


def _scan_elements(root: Any) -> tuple[tuple[str, str], ...]:
    found: list[tuple[str, str]] = []
    for element in root.iter():
        if element.tag == "include-fragment":
            found.append(("fragment", element.get("fragment-id", "")))
            continue
        if schema_id := element.attrib.get("schema-id", ""):
            found.append(("schema", schema_id))
        attribute = backend_attribute(element.tag)
        if attribute is not None and (backend_id := element.attrib.get(attribute, "")):
            found.append(("backend", backend_id))
    return tuple(found)


def _element_references(xml: str, fragment: bool) -> tuple[tuple[str, str], ...] | None:
    """(what, raw value) for each fragment include, schema-id and backend attribute, in element order.

    None when the text does not parse: those errors are reported by the policy validators.
    """
    key = (xml, fragment)
    if key in _ELEMENT_REFERENCES:
        return _ELEMENT_REFERENCES[key]
    try:
        found = _scan_elements(parse_policy_xml(f"<fragment>{xml}</fragment>" if fragment else xml))
    except ElementTree.ParseError:
        found = None
    return _remember(key, found)


def _remember(key: tuple[str, bool], found: tuple[tuple[str, str], ...] | None) -> tuple[tuple[str, str], ...] | None:
    if len(_ELEMENT_REFERENCES) >= _ELEMENT_REFERENCES_CAP:
        _ELEMENT_REFERENCES.clear()
    _ELEMENT_REFERENCES[key] = found
    return found


def note_parsed_policy(xml: str, root: Any) -> None:
    """Keep the findings for a policy document that the syntax check has just parsed.

    `root` must be what `parse_policy_xml(xml)` returns, which is what `_element_references` would parse
    for the same text (not a fragment). The scan only reads the tree, and the syntax check has already
    refused a text that does not parse, so the two paths agree on every text this is called with.
    """
    key = (xml, False)
    if key not in _ELEMENT_REFERENCES:
        _remember(key, _scan_elements(root))


def forget_references_except(texts: Collection[str]) -> None:
    """Drop the findings kept for any text that is not one of `texts`."""
    for key in [key for key in _ELEMENT_REFERENCES if key[0] not in texts]:
        del _ELEMENT_REFERENCES[key]


def policy_references(xml: str, cfg: GatewayConfig, *, fragment: bool = False) -> list[tuple[str, str]]:
    """(kind, target) for each resource one policy document or fragment names.

    Values only known at run time (expressions, Key Vault named values) are left
    out. A named value target is its ID when configured, else the name as written.
    """
    found: list[tuple[str, str]] = []
    for name in named_value_references(xml):
        found.append(("named_value", _find_named_value(cfg, name)[0]))
    for what, raw in _element_references(xml, fragment) or ():
        if what == "fragment":
            found.append(("policy_fragment", resolve_named_values_in_text(raw, cfg)))
        elif target := _literal_id(raw, cfg):
            found.append(("global_schema" if what == "schema" else "backend", target))
    return found


def _is_hand_authored(route: RouteConfig, cfg: GatewayConfig) -> bool:
    """A route written in the config, not one materialised from an API operation."""
    return route.api_id not in cfg.apis


def _authored_policy_entries(cfg: GatewayConfig) -> list[tuple[str, str]]:
    """(location, xml) for policy documents, leaving out copies on materialised routes."""
    entries: list[tuple[str, str]] = [
        (f"gateway document {index}", xml) for index, xml in enumerate(cfg.policies_xml_documents) if xml
    ]
    if cfg.policies_xml:
        entries.append(("gateway", cfg.policies_xml))
    entries.extend(_scope_policy_xml_entries(cfg))
    for api_id, api in cfg.apis.items():
        entries.extend(_api_policy_xml_entries(api_id, api))
    for route in cfg.routes:
        if _is_hand_authored(route, cfg):
            entries.extend(_route_policy_xml_entries(route))
    return entries


def _policy_documents(cfg: GatewayConfig) -> Iterator[tuple[str, str, str, bool]]:
    """(source, error prefix, xml, is fragment) for every policy text in the config."""
    for location, xml in _authored_policy_entries(cfg):
        yield f"policy at {location}", f"Invalid policy XML at {location}", xml, False
    for fragment_id, xml in cfg.policy_fragments.items():
        yield f"policy fragment {fragment_id}", f"Invalid policy fragment at {fragment_id}", xml, True
    for api_id, api in cfg.apis.items():
        resolvers = api.graphql.resolvers if api.graphql is not None else {}
        for resolver_id, resolver in resolvers.items():
            source = f"GraphQL resolver {api_id}:{resolver_id}"
            yield source, f"Invalid GraphQL API at {api_id}", resolver.policies_xml, False


def _each(source: str, kind: str, targets: Iterable[str | None]) -> Iterator[Reference]:
    return (Reference(source, kind, target) for target in targets if target)


def _routing_references(cfg: GatewayConfig) -> Iterator[Reference]:  # noqa: C901 - one branch per field, written out so no generator is made per field
    """Fields on APIs, operations and hand-authored routes."""
    for api_id, api in cfg.apis.items():
        owners: list[tuple[str, Any]] = [(f"API {api_id}", api)]
        owners.extend((f"operation {api_id}:{key}", operation) for key, operation in api.operations.items())
        for source, owner in owners:
            # What `_each` yields for each field in turn, without a generator for every one of ten thousand owners.
            if owner.backend:
                yield Reference(source, "backend", owner.backend)
            if owner.api_version_set:
                yield Reference(source, "api_version_set", owner.api_version_set)
            for target in owner.products or ():
                if target:
                    yield Reference(source, "product", target)
            for target in owner.tags:
                if target:
                    yield Reference(source, "tag", target)
    for route in cfg.routes:
        if _is_hand_authored(route, cfg):
            source = f"route {route.name}"
            yield from _each(source, "backend", [route.backend])
            yield from _each(source, "api_version_set", [route.api_version_set])
            yield from _each(source, "product", [route.product, *route.products])


def _field_references(cfg: GatewayConfig) -> Iterator[Reference]:
    yield from _routing_references(cfg)
    for backend_id, backend in cfg.backends.items():
        yield from _each(f"pool {backend_id}", "backend", [member.backend_id for member in backend.pool])
    for product_id, product in cfg.products.items():
        yield from _each(f"product {product_id}", "tag", product.tags)
        yield from _each(f"product {product_id}", "group", product.groups)
    for group_id, group in cfg.groups.items():
        yield from _each(f"group {group_id}", "user", group.users)
    for subscription_id, subscription in cfg.subscription.subscriptions.items():
        yield from _each(f"subscription {subscription_id}", "product", subscription.products)
        yield from _each(f"subscription {subscription_id}", "api", [subscription.api_id])


def _walk(cfg: GatewayConfig) -> Iterator[tuple[Reference, str | None]]:
    """Each reference once, with the error prefix of the policy text it came from."""
    seen: set[Reference] = set()

    def fresh(reference: Reference) -> bool:
        if reference in seen:
            return False
        seen.add(reference)
        return True

    for reference in _field_references(cfg):
        if fresh(reference):
            yield reference, None
    for source, prefix, xml, is_fragment in _policy_documents(cfg):
        for kind, target in policy_references(xml, cfg, fragment=is_fragment):
            reference = Reference(source, kind, target)
            if fresh(reference):
                yield reference, prefix


def _collection(cfg: GatewayConfig, kind: str) -> Any:
    return {
        "backend": cfg.backends,
        "named_value": cfg.named_values,
        "policy_fragment": cfg.policy_fragments,
        "api_version_set": cfg.api_version_sets,
        "product": cfg.products,
        "tag": cfg.tags,
        "group": cfg.groups,
        "user": cfg.users,
        "api": cfg.apis,
        "global_schema": cfg.global_schemas,
    }[kind]


def references(cfg: GatewayConfig) -> list[Reference]:
    """Every reference in the config, fields first and then policy text."""
    return [reference for reference, _ in _walk(cfg)]


def referrers(cfg: GatewayConfig, kind: str, target: str) -> list[str]:
    """Where a resource is still in use, as 'API chat' style locations."""
    return [item.source for item in references(cfg) if item.kind == kind and item.target == target]


def missing_references(cfg: GatewayConfig) -> list[Reference]:
    """References whose target is not configured."""
    return [item for item in references(cfg) if item.target not in _collection(cfg, item.kind)]


_KIND_LABELS = {"backend": "backend", "named_value": "named value"}


def validate_references(cfg: GatewayConfig) -> None:
    """Reject unknown fragments, backends and named values, as Azure does at save."""
    missing = [
        (reference, prefix)
        for reference, prefix in _walk(cfg)
        if reference.kind in ENFORCED_KINDS and reference.target not in _collection(cfg, reference.kind)
    ]
    for kind in ENFORCED_KINDS:
        of_kind = [(reference, prefix) for reference, prefix in missing if reference.kind == kind]
        if not of_kind:
            continue
        if kind == "policy_fragment":
            raise ValueError(f"Unknown policy fragment referenced: {of_kind[0][0].target}")
        label = _KIND_LABELS[kind]
        in_fields = [reference for reference, prefix in of_kind if prefix is None]
        if in_fields:
            raise ValueError(
                "; ".join(f"unknown {label} referenced by {item.source}: {item.target}" for item in in_fields)
            )
        first_prefix = of_kind[0][1]
        names = sorted({reference.target for reference, prefix in of_kind if prefix == first_prefix})
        raise ValueError(f"{first_prefix}: unknown {label} referenced by policy: {', '.join(names)}")
