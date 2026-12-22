"""Which fields of a management resource are secret, for both directions.

A GET masks them (`mask_secrets`); a PUT that sends the mask back keeps what is
stored (`restore_secrets`). Both read the same `SecretShape`, so a field cannot
be masked on the way out without also being restored on the way in.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from app.management_body import SECRET_MASK, is_mask


@dataclass(frozen=True)
class SecretShape:
    # Dotted paths to secret strings, e.g. "eventhub.connection_string".
    fields: tuple[str, ...] = ()
    # Fields holding a name-to-secret mapping; every value is secret.
    maps: tuple[str, ...] = ()
    # URL fields whose user-info and query values are secret.
    urls: tuple[str, ...] = ()


BACKEND_SECRETS = SecretShape(
    fields=("basic_password", "authorization_parameter"),
    maps=("header_credentials", "query_credentials"),
    urls=("url",),
)
LOGGER_SECRETS = SecretShape(
    fields=(
        "application_insights.connection_string",
        "application_insights.instrumentation_key",
        "eventhub.connection_string",
    )
)


def _holder(payload: dict[str, Any], path: str) -> tuple[dict[str, Any] | None, str]:
    """The dict that directly holds a dotted path's last key, or None when a parent is absent."""
    *parents, key = path.split(".")
    current: Any = payload
    for name in parents:
        current = current.get(name) if isinstance(current, dict) else None
    return (current if isinstance(current, dict) else None), key


def _read(payload: dict[str, Any], path: str) -> Any:
    holder, key = _holder(payload, path)
    return holder.get(key) if holder is not None else None


def mask_url(value: str) -> str:
    """A URL with its user-info and every query value replaced by the mask."""
    try:
        parsed = urlsplit(value)
    except ValueError:
        return SECRET_MASK
    host = parsed.netloc.rsplit("@", 1)[-1]
    netloc = SECRET_MASK + "@" + host if "@" in parsed.netloc else host
    query = urlencode([(key, SECRET_MASK) for key, _ in parse_qsl(parsed.query, keep_blank_values=True)])
    return urlunsplit((parsed.scheme, netloc, parsed.path, query, parsed.fragment))


def _nothing_stored(what: str) -> ValueError:
    return ValueError(f"{what} is the secret mask, and there is no stored value to keep; send the real value")


def _restore_query(sent: str, stored: str, field: str) -> str:
    kept: dict[str, list[str]] = {}
    for key, value in parse_qsl(stored, keep_blank_values=True):
        kept.setdefault(key, []).append(value)
    pairs = []
    for key, value in parse_qsl(sent, keep_blank_values=True):
        if is_mask(value):
            if not kept.get(key):
                raise _nothing_stored(f"{field} query parameter {key}")
            value = kept[key].pop(0)
        pairs.append((key, value))
    return urlencode(pairs)


def _restore_url(sent: str, stored: str | None, field: str) -> str:
    """The sent URL with each masked part replaced by the stored URL's part."""
    if SECRET_MASK not in sent and "%2A%2A%2A" not in sent:
        return sent
    if stored is None:
        raise _nothing_stored(field)
    if sent in (SECRET_MASK, mask_url(stored)):
        return stored  # unchanged: keep the stored text exactly
    new, old = urlsplit(sent), urlsplit(stored)
    netloc = new.netloc
    if netloc.startswith(SECRET_MASK + "@"):
        if "@" not in old.netloc:
            raise _nothing_stored(f"{field} user-info")
        netloc = old.netloc.rsplit("@", 1)[0] + "@" + netloc.split("@", 1)[1]
    return urlunsplit((new.scheme, netloc, new.path, _restore_query(new.query, old.query, field), new.fragment))


def mask_secrets(shape: SecretShape, payload: dict[str, Any]) -> dict[str, Any]:
    """A copy of a stored resource with every secret replaced by the mask."""
    masked = copy.deepcopy(payload)
    for path in shape.fields:
        holder, key = _holder(masked, path)
        if holder is not None and holder.get(key) is not None:
            holder[key] = SECRET_MASK
    for field in shape.maps:
        masked[field] = dict.fromkeys(masked.get(field) or {}, SECRET_MASK)
    for field in shape.urls:
        if isinstance(masked.get(field), str):
            masked[field] = mask_url(masked[field])
    return masked


def _restore_map(field: str, sent: dict[str, Any], kept_map: dict[str, Any]) -> dict[str, Any]:
    missing = sorted(name for name, value in sent.items() if is_mask(value) and name not in kept_map)
    if missing:
        raise _nothing_stored(f"{field} {', '.join(missing)}")
    return {name: kept_map[name] if is_mask(value) else value for name, value in sent.items()}


def restore_secrets(shape: SecretShape, payload: dict[str, Any], stored: dict[str, Any] | None) -> dict[str, Any]:
    """A copy of a PUT body with the stored secret wherever the body sent the mask.

    Raises ValueError when the body sends the mask for a secret that is not stored.
    """
    stored = stored or {}
    restored = copy.deepcopy(payload)
    for path in shape.fields:
        holder, key = _holder(restored, path)
        if holder is not None and is_mask(holder.get(key)):
            kept = _read(stored, path)
            if kept is None:
                raise _nothing_stored(path)
            holder[key] = kept
    for field in shape.maps:
        restored[field] = _restore_map(field, restored.get(field) or {}, stored.get(field) or {})
    for field in shape.urls:
        if isinstance(restored.get(field), str):
            restored[field] = _restore_url(restored[field], stored.get(field), field)
    return restored
