"""The header and footer the portal and its editor share with the operator console."""

from __future__ import annotations

import os
from html import escape
from pathlib import Path
from typing import Literal

SITE_CSS = (Path(__file__).parent / "static" / "site-chrome.css").read_text(encoding="utf-8")
PROJECT_NOTICE = (
    "Opinionated local simulator of Azure API Management for quick local feedback. "
    "Not affiliated with, endorsed by, or supported by Microsoft."
)
PORTAL_SUMMARY = "Browse published products, request a subscription, and try API calls against the local simulator."


def operator_console_url() -> str:
    """The console this gateway serves, unless the variable names another."""
    return os.getenv("OPERATOR_CONSOLE_URL", "/apim/console/")


def site_header(current: Literal["portal", "editor"]) -> str:
    """Same items, order and size as the console's header; only the highlighted item differs."""
    items = [
        (
            "console",
            operator_console_url(),
            "Console",
            "Manage APIs, products and subscriptions, and read request traces.",
        ),
        ("portal", "/apim/portal", "Developer portal", PORTAL_SUMMARY),
        (
            "editor",
            "/apim/portal/editor",
            "Edit portal",
            "Change how the developer portal looks: save a draft, preview it, then publish it.",
        ),
    ]
    links = "".join(
        f'<a href="{escape(url, quote=True)}" title="{summary}" data-app-link'
        f"{' aria-current=page' if key == current else ''}>{label}</a>"
        for key, url, label, summary in items
    )
    return (
        f'<header class="site-header"><strong>APIM Simulator</strong><nav aria-label="Applications">{links}</nav>'
        '<label class="site-appearance">Appearance <select id="theme-select"><option value="system">System</option>'
        '<option value="light">Light</option><option value="dark">Dark</option></select></label></header>'
        '<script src="/apim/portal/assets/theme.js"></script>'
    )


def site_footer() -> str:
    return f'<footer class="site-footer"><p>{PROJECT_NOTICE}</p></footer>'
