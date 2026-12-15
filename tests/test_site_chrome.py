from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import GatewayConfig, PortalConfig
from app.control_plane import ControlPlaneConfig
from app.main import create_app
from app.portal import render_portal_page
from app.portal_customization import PortalPage, PortalSite
from app.site_chrome import PROJECT_NOTICE, site_header

ROOT = Path(__file__).parent.parent


@pytest.fixture
def client():
    cfg = GatewayConfig(portal=PortalConfig(enabled=True), control_plane=ControlPlaneConfig(enabled=True))
    with TestClient(create_app(config=cfg), base_url="http://gateway.test:8100") as test_client:
        yield test_client


def test_the_console_and_portal_headers_use_the_same_css() -> None:
    console = (ROOT / "ui/src/site-chrome.css").read_text()
    assert (ROOT / "app/static/site-chrome.css").read_text() == console


def test_the_console_and_portal_headers_list_the_same_items_in_the_same_order() -> None:
    source = (ROOT / "ui/src/SiteChrome.tsx").read_text()
    console = [label.strip() for label in re.findall(r"<a\b.*?>\s*([A-Z][a-z ]+?)\s*</a>", source, re.DOTALL)]
    assert re.findall(r"<a\b[^>]*>([^<]+)</a>", site_header("portal")) == console
    assert len(console) == 3


@pytest.mark.parametrize(
    ("path", "current"),
    [("/apim/portal", "Developer portal"), ("/apim/portal/editor", "Edit portal")],
)
def test_each_page_marks_where_you_are_and_has_one_footer(client: TestClient, path: str, current: str) -> None:
    page = client.get(path).text
    header = page[page.index('<header class="site-header"') : page.index("</header>")]
    assert re.findall(r"aria-current=page>([^<]+)<", header) == [current]
    assert page.count(PROJECT_NOTICE) == 1
    assert not re.search(r"__SITE_\w+__", page)


def test_the_portal_links_all_three_addresses(client: TestClient, monkeypatch) -> None:
    monkeypatch.setenv("OPERATOR_CONSOLE_URL", "http://console.test:3107")
    page = client.get("/apim/portal").text
    guide = page[page.index('class="surface-guide"') :]
    for url in ("http://gateway.test:8100", "http://gateway.test:8100/apim/portal", "http://console.test:3107"):
        assert f'<a href="{url}">{url}</a>' in guide


def test_the_console_link_is_the_one_this_gateway_serves(client: TestClient, monkeypatch) -> None:
    monkeypatch.delenv("OPERATOR_CONSOLE_URL", raising=False)
    page = client.get("/apim/portal").text
    assert '<a href="/apim/console/"' in page
    console = "http://gateway.test:8100/apim/console/"
    assert f'<a href="{console}">{console}</a>' in page
    assert client.get(console).status_code == 200


def test_each_header_link_says_what_it_is_for_on_hover() -> None:
    source = (ROOT / "ui/src/SiteChrome.tsx").read_text()
    titles = re.findall(r'<a\b[^>]*?title="([^"]+)"', site_header("portal"))
    assert len(titles) == 3
    assert re.findall(r'title="([^"]+)"', source) == titles


def test_the_unedited_home_page_does_not_repeat_the_header() -> None:
    page = render_portal_page(PortalSite(), user_header="x-user")
    assert '<h1 class="visually-hidden">Developer Portal</h1>' in page
    assert page.count("Browse published products") == 1


def test_a_home_page_the_operator_wrote_is_shown() -> None:
    site = PortalSite(pages=[PortalPage(slug="home", title="Welcome", content="Our APIs.")])
    page = render_portal_page(site, user_header="x-user")
    assert "<h1>Welcome</h1>" in page
    assert ">Our APIs.</p>" in page


@pytest.mark.parametrize("path", ["/", "/apim/portal", "/apim/portal/editor", "/apim/portal/pages/home"])
def test_a_browser_asks_whether_each_page_has_changed(client: TestClient, path: str) -> None:
    response = client.get(path, headers={"Accept": "text/html"})
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-cache"


@pytest.mark.parametrize("config", ["ui/nginx.conf", "examples/todo-app/frontend-astro/nginx.conf"])
def test_a_browser_asks_whether_each_site_has_changed(config: str) -> None:
    assert '\n    add_header Cache-Control "no-cache";' in (ROOT / config).read_text()
