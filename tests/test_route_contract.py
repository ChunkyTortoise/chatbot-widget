"""The widget, its demo pages and the README must use routes the API serves."""

import re
from pathlib import Path

import pytest
from starlette.routing import Match

from api.main import app

ROOT = Path(__file__).resolve().parent.parent
SAMPLE_ID = "3f0c1d9e-0000-4000-8000-000000000000"


def _served(method: str, path: str) -> bool:
    scope = {
        "type": "websocket" if method == "WS" else "http",
        "method": method,
        "path": path,
        "root_path": "",
        "headers": [],
    }
    return any(route.matches(scope)[0] == Match.FULL for route in app.routes)


def _readme_routes() -> list[tuple[str, str]]:
    rows = re.findall(
        r"^\| `([A-Z]+)` \| `([^`?]+)", (ROOT / "README.md").read_text(), re.M
    )
    return [(method, re.sub(r"\{\w+\}", SAMPLE_ID, path)) for method, path in rows]


def test_widget_websocket_path_is_served():
    source = (ROOT / "widget" / "src" / "chatbot.js").read_text()
    paths = re.findall(r'WS_HOST \+ "([^"]+)"', source)
    assert len(paths) == 1
    assert _served("WS", paths[0] + SAMPLE_ID)


@pytest.mark.parametrize("page", ["widget/index.html", "api/static/demo.html"])
def test_demo_pages_load_a_script_the_api_serves(page):
    html = (ROOT / page).read_text()
    sources = re.findall(r"""(?:src=|script\.src = )["'](/[^"']+)["']""", html)
    assert len(sources) == 1
    assert _served("GET", sources[0])


def test_every_readme_route_is_served():
    routes = _readme_routes()
    assert len(routes) > 20
    assert [route for route in routes if not _served(*route)] == []


def test_every_api_route_is_in_the_readme():
    documented = _readme_routes()
    served = [
        (method.upper(), re.sub(r"\{\w+\}", SAMPLE_ID, path))
        for path, methods in app.openapi()["paths"].items()
        for method in methods
    ]
    assert len(served) > 20
    assert [route for route in served if route not in documented] == []
