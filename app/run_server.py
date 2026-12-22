from __future__ import annotations

import json
import os
import sys
from ipaddress import ip_network
from pathlib import Path
from string import Template

import uvicorn

from app import sample_data
from app.http_protocol import SpellingH11Protocol


def _with_trusted_proxy(rendered: str, proxy_cidr: str) -> str:
    config = json.loads(rendered)
    proxies = config.setdefault("network_security", {}).setdefault("trusted_proxy_cidrs", [])
    cidr = str(ip_network(proxy_cidr, strict=False))
    if cidr not in proxies:
        proxies.append(cidr)
    return json.dumps(config)


def _prepare_runtime_config() -> None:
    source = os.getenv("APIM_CONFIG_SOURCE_PATH", "").strip()
    target = os.getenv("APIM_CONFIG_PATH", "").strip()

    if not source or not target or source == target:
        return

    source_path = Path(source)
    if sample_data.in_use():
        source_path = source_path.parent / sample_data.SAMPLE
    if not source_path.exists():
        raise FileNotFoundError(f"APIM_CONFIG_SOURCE_PATH does not exist: {source_path}")

    target_path = Path(target)
    if target_path.exists():
        return

    rendered = source_path.read_text(encoding="utf-8")
    if os.getenv("APIM_CONFIG_TEMPLATE_SUBSTITUTE", "").strip().lower() in {"1", "true", "yes", "on"}:
        rendered = Template(rendered).safe_substitute(os.environ)

    rendered = _anchor_fragment_directory(rendered, source_path.parent)

    proxy_cidr = os.getenv("APIM_CONFIG_TRUSTED_PROXY_CIDR", "").strip()
    if proxy_cidr:
        rendered = _with_trusted_proxy(rendered, proxy_cidr)

    target_path.parent.mkdir(parents=True, exist_ok=True)
    target_path.write_text(rendered, encoding="utf-8")


def _anchor_fragment_directory(rendered: str, source_dir: Path) -> str:
    """Keep a relative policy_fragments_directory pointing beside the source config after staging."""
    if "policy_fragments_directory" not in rendered:
        return rendered
    config = json.loads(rendered)
    directory = config.get("policy_fragments_directory")
    if not isinstance(directory, str) or not directory or Path(directory).is_absolute():
        return rendered
    config["policy_fragments_directory"] = str((source_dir / directory).resolve())
    return json.dumps(config)


def _check_config_file() -> None:
    """Stop with one readable message, not a traceback, when the configuration file cannot be used."""
    if not os.getenv("APIM_CONFIG_PATH", "").strip():
        return
    from app.config import ConfigFileError, load_config
    from app.management_gateway import ManagementGatewaySettings

    try:
        if ManagementGatewaySettings.from_env() is not None:
            return  # A router loads no configuration of its own.
    except ValueError as exc:
        sys.exit(f"apim-simulator did not start. {exc}")

    try:
        load_config()
    except ConfigFileError as exc:
        sys.exit(f"apim-simulator did not start. {exc}")


def main() -> None:
    try:
        _prepare_runtime_config()
    except FileNotFoundError as exc:
        sys.exit(f"apim-simulator did not start. {exc}")
    _check_config_file()
    port = int(os.getenv("PORT", "8000"))
    if sample_data.in_use():
        sample_data.start(port)
    uvicorn.run(
        "app.main:app",
        host="0.0.0.0",
        port=port,
        access_log=False,
        proxy_headers=False,
        # httptools, if something installs it, accepts requests with no Host or two; h11 refuses them.
        # The subclass also keeps the caller's header spellings for context.Request.Headers.
        http=SpellingH11Protocol,
    )


if __name__ == "__main__":
    main()
