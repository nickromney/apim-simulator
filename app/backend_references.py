"""Backend references that Azure rejects at save, checked at config load and management writes."""

from __future__ import annotations

import os
from typing import Any

from defusedxml import ElementTree

from app.config import GatewayConfig
from app.named_values import NAMED_VALUE_PATTERN, _find_named_value, named_value_env_var
from app.policy_rawxml import parse_policy_xml

# (element tag, attribute naming a backend by ID). The azure-openai-* tags are
# aliases of the llm-* policies.
BACKEND_ID_ATTRIBUTES: tuple[tuple[str, str], ...] = (
    ("set-backend-service", "backend-id"),
    ("llm-content-safety", "backend-id"),
    ("llm-semantic-cache-lookup", "embeddings-backend-id"),
    ("azure-openai-semantic-cache-lookup", "embeddings-backend-id"),
)
_ATTRIBUTE_BY_TAG = dict(BACKEND_ID_ATTRIBUTES)


def _literal_backend_id(value: str, cfg: GatewayConfig) -> str | None:
    """The backend ID a value names, or None when it is only known at run time."""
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


def unknown_policy_backends(xml: str, cfg: GatewayConfig, *, fragment: bool = False) -> list[str]:
    """Sorted backend IDs named by literal policy attributes that are not configured."""
    try:
        root = parse_policy_xml(f"<fragment>{xml}</fragment>" if fragment else xml)
    except ElementTree.ParseError:
        return []  # syntax errors are reported by the policy validators
    missing: set[str] = set()
    for element in root.iter():
        attribute = _ATTRIBUTE_BY_TAG.get(element.tag)
        if attribute is None:
            continue
        backend_id = _literal_backend_id(element.attrib.get(attribute, ""), cfg)
        if backend_id and backend_id not in cfg.backends:
            missing.add(backend_id)
    return sorted(missing)


def validate_policy_backend_references(xml: str, cfg: GatewayConfig, *, fragment: bool = False) -> None:
    missing = unknown_policy_backends(xml, cfg, fragment=fragment)
    if missing:
        raise ValueError(f"unknown backend referenced by policy: {', '.join(missing)}")


def config_backend_reference_errors(cfg: GatewayConfig) -> list[str]:
    """Non-policy references to backends that are not configured."""
    errors: list[str] = []
    for api_id, api in cfg.apis.items():
        if api.backend and api.backend not in cfg.backends:
            errors.append(f"unknown backend referenced by API {api_id}: {api.backend}")
        for operation_id, operation in api.operations.items():
            if operation.backend and operation.backend not in cfg.backends:
                errors.append(f"unknown backend referenced by operation {api_id}:{operation_id}: {operation.backend}")
    for backend_id, backend in cfg.backends.items():
        for member in backend.pool:
            if member.backend_id not in cfg.backends:
                errors.append(f"unknown backend referenced by pool {backend_id}: {member.backend_id}")
    return errors


def validate_backend_references(cfg: GatewayConfig) -> None:
    """Reject unknown backend IDs in API fields, pools, fragments and policy documents."""
    from app.config import _policy_xml_entries

    errors = config_backend_reference_errors(cfg)
    if errors:
        raise ValueError("; ".join(errors))
    for fragment_id, xml in cfg.policy_fragments.items():
        try:
            validate_policy_backend_references(xml, cfg, fragment=True)
        except ValueError as exc:
            raise ValueError(f"Invalid policy fragment at {fragment_id}: {exc}") from exc
    for location, xml in _policy_xml_entries(cfg):
        try:
            validate_policy_backend_references(xml, cfg)
        except ValueError as exc:
            raise ValueError(f"Invalid policy XML at {location}: {exc}") from exc


def backend_referrers(cfg: GatewayConfig, backend_id: str) -> list[str]:
    """Where a configured backend is still in use, as 'API chat' style locations."""
    from app.config import _policy_xml_entries as policy_xml_entries

    found: list[str] = []
    for api_id, api in cfg.apis.items():
        if api.backend == backend_id:
            found.append(f"API {api_id}")
        found.extend(
            f"operation {api_id}:{operation_id}"
            for operation_id, operation in api.operations.items()
            if operation.backend == backend_id
        )
    found.extend(
        f"pool {pool_id}"
        for pool_id, pool in cfg.backends.items()
        if pool_id != backend_id and any(member.backend_id == backend_id for member in pool.pool)
    )
    probe: Any = cfg.model_copy(update={"backends": {}})
    found.extend(
        f"policy at {location}"
        for location, xml in policy_xml_entries(cfg)
        if backend_id in unknown_policy_backends(xml, probe)
    )
    found.extend(
        f"policy fragment {fragment_id}"
        for fragment_id, xml in cfg.policy_fragments.items()
        if backend_id in unknown_policy_backends(xml, probe, fragment=True)
    )
    return found
