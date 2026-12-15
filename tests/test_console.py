"""The static operator console: plain files the gateway serves itself, with no build step."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from app.config import GatewayConfig
from app.control_plane import ControlPlaneConfig
from app.main import create_app

ROOT = Path(__file__).parent.parent
CONSOLE = ROOT / "app" / "console"
MEDIA_TYPES = {".html": "text/html", ".css": "text/css", ".js": "text/javascript"}
SCRIPTS = sorted(CONSOLE.glob("*.js"))


@pytest.fixture
def client():
    cfg = GatewayConfig(control_plane=ControlPlaneConfig(enabled=True))
    with TestClient(create_app(config=cfg), base_url="http://gateway.test:8100") as test_client:
        yield test_client


def test_the_console_is_served_as_it_is_on_disk(client) -> None:
    index = client.get("/apim/console/")
    assert index.status_code == 200
    assert index.text == (CONSOLE / "index.html").read_text()
    files = [path for path in CONSOLE.iterdir() if path.is_file()]
    assert {path.suffix for path in files} == set(MEDIA_TYPES), "only HTML, CSS and JavaScript"
    for path in files:
        served = client.get(f"/apim/console/{path.name}")
        assert served.status_code == 200, path.name
        assert served.headers["content-type"].startswith(MEDIA_TYPES[path.suffix]), path.name
        assert served.text == path.read_text(), path.name
        # Rechecked on every load, so a restarted simulator never shows an old page.
        assert served.headers["cache-control"] == "no-cache", path.name
    assert client.get("/apim/console/missing.js").status_code == 404


def test_the_console_does_not_take_gateway_or_management_paths(client) -> None:
    assert client.get("/apim/health").status_code == 200
    assert client.get("/apim/management/status").status_code == 401


def test_the_console_loads_nothing_from_elsewhere() -> None:
    """It must work offline and under a strict Content-Security-Policy."""
    html = (CONSOLE / "index.html").read_text()
    css = (CONSOLE / "console.css").read_text()

    assert re.findall(r"<script\b[^>]*>", html) == ['<script type="module" src="console.js">']
    assert re.findall(r'<link\b[^>]*rel="stylesheet"[^>]*>', html) == ['<link rel="stylesheet" href="console.css">']
    # An empty icon, as on the landing page: without it the browser asks the gateway for
    # /favicon.ico on every load, and the 404 shows in the operator's own logs and traces.
    assert re.findall(r'<link\b[^>]*rel="icon"[^>]*>', html) == ['<link rel="icon" href="data:,">']
    assert "<style" not in html and not re.search(r"\sstyle=", html)
    assert not re.search(r"\son[a-z]+=", html), "inline event handlers"
    for name, text in (("index.html", html), ("console.css", css)):
        assert not re.search(r"""(?:src|href|url\()\s*=?\s*["']?(?:https?:)?//""", text), name
    assert "@import" not in css


@pytest.mark.parametrize("script", SCRIPTS, ids=lambda path: path.name)
def test_each_script_imports_only_its_neighbours_and_never_parses_html(script: Path) -> None:
    text = script.read_text()
    imported = re.findall(r"""^\s*(?:import|export)\b[^'"]*?from\s+['"]([^'"]+)['"]""", text, re.MULTILINE)
    for target in imported:
        assert target.startswith("./"), f"{script.name} imports {target}"
        assert (CONSOLE / target[2:]).is_file(), f"{script.name} imports {target}, which is not there"
    assert "import(" not in text, "no dynamic imports"
    # Data from the API is never parsed as HTML, and nothing is evaluated.
    for banned in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function"):
        assert banned not in text, banned
    # The client secret and the token stay in memory.
    assert "localStorage" not in text and "sessionStorage" not in text


def test_the_pure_console_modules_pass_their_node_tests() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    tests = sorted(str(path) for path in (ROOT / "tests" / "console").glob("*.test.mjs"))
    result = subprocess.run([node, "--test", *tests], cwd=ROOT, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
