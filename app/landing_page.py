"""The page a browser gets from the gateway's root: where to go next and one call to try."""

from __future__ import annotations

import os
from html import escape

from app.config import GatewayConfig, RouteConfig
from app.security import route_has_open_product, route_subscription_required

_STYLE = """
:root { color-scheme: light dark; --bg:#f3f2f1; --panel:#fff; --ink:#242424; --muted:#605e5c; --line:#d2d0ce; --accent:#0067b8; }
@media (prefers-color-scheme: dark) {
  :root { --bg:#111827; --panel:#1f2937; --ink:#f3f4f6; --muted:#c4cbd5; --line:#4b5563; --accent:#7cb8ff; }
}
* { box-sizing:border-box; }
body { margin:0; background:var(--bg); color:var(--ink); font:16px/1.5 system-ui,sans-serif; }
main { max-width:46rem; margin:0 auto; padding:2.5rem 1rem; }
h1 { margin:0; font-size:1.6rem; }
h2 { margin:2rem 0 .6rem; font-size:1.05rem; }
p { margin:.3rem 0; color:var(--muted); }
a { color:var(--accent); }
ul { margin:0; padding:0; list-style:none; background:var(--panel); border:1px solid var(--line); }
li { display:flex; flex-wrap:wrap; gap:.1rem .8rem; padding:.6rem .9rem; border-top:1px solid var(--line); }
li:first-child { border-top:0; }
li span { color:var(--muted); }
code, pre { font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:.9rem; overflow-wrap:anywhere; }
pre { margin:0; padding:.9rem; background:var(--panel); border:1px solid var(--line); white-space:pre-wrap; user-select:all; }
"""


def wants_html(accept: str) -> bool:
    """Browsers name text/html; curl, HTTPX and most API clients send */* or JSON."""
    return any(
        part.split(";", 1)[0].strip().lower() == "text/html" and "q=0" not in part.replace(" ", "").split(";")
        for part in accept.split(",")
    )


def _needs_key(cfg: GatewayConfig, route: RouteConfig) -> bool:
    return route_subscription_required(cfg, route) and not route_has_open_product(cfg, route)


def _example_path(route: RouteConfig) -> str | None:
    """The path of an operation that a plain GET can call, or None when a value must be filled in."""
    if route.url_template is None or (route.methods and "GET" not in route.methods) or route.host_match:
        return None
    path = f"/{(route.api_path_prefix or route.path_prefix).strip('/')}/{route.url_template.lstrip('/')}".rstrip("/")
    return None if "{" in path or "*" in path or route.api_version_set else path


def _example_call(cfg: GatewayConfig, origin: str) -> tuple[str, bool]:
    """A curl to show, and whether the reader has to supply a subscription key."""
    candidates = [(route, path) for route in cfg.routes if (path := _example_path(route)) is not None]
    candidates.sort(key=lambda item: _needs_key(cfg, item[0]))
    if not candidates:
        return f"curl '{origin}/apim/health'", False
    route, path = candidates[0]
    if not _needs_key(cfg, route):
        return f"curl '{origin}{path}'", False
    header = (route.subscription_header_names or cfg.subscription.header_names or ["Ocp-Apim-Subscription-Key"])[0]
    return f"curl -H '{header}: YOUR-KEY' '{origin}{path}'", True


def _link(href: str, label: str, note: str) -> str:
    return f'<li><a href="{escape(href, quote=True)}">{escape(label)}</a><span>{escape(note)}</span></li>'


def render_landing_page(cfg: GatewayConfig, *, origin: str) -> str:
    links = []
    if cfg.tenant_access.enabled or cfg.control_plane.enabled:
        console = os.getenv("OPERATOR_CONSOLE_URL", "http://localhost:3007")
        links.append(_link(console, "Operator console", "Edit policies, send requests and read traces"))
    if cfg.portal.enabled:
        links.append(_link("/apim/portal", "Developer portal", "Browse APIs and get a subscription key"))
    links.append(_link("/apim/health", "Health check", "Is the gateway up?"))

    call, needs_key = _example_call(cfg, origin)
    key_note = "<p>Replace <code>YOUR-KEY</code> with a subscription key.</p>" if needs_key else ""
    prefixes = sorted({route.path_prefix or "/" for route in cfg.routes})
    listed = "".join(f"<li><code>{escape(prefix)}</code></li>" for prefix in prefixes)
    paths = f"<h2>Configured paths</h2><ul>{listed}</ul>" if prefixes else "<p>No APIs are configured yet.</p>"
    name = escape(cfg.service.display_name)
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<link rel="icon" href="data:,"><title>{name}</title>'
        f"<style>{_STYLE}</style></head><body><main>"
        f"<h1>{name}</h1><p>The gateway is running. It answers API calls at this address.</p>"
        f"<h2>Open</h2><ul>{''.join(links)}</ul>"
        f"<h2>Try a call</h2><pre>{escape(call)}</pre>{key_note}{paths}"
        "</main></body></html>"
    )
