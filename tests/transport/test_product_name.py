"""Everything a person or a music app sees calls the product lbbridge."""

import re
import tomllib
from pathlib import Path
from xml.etree.ElementTree import fromstring

from support.accounts import login
from support.catalog import body, get

from lbbridge.providers.agent import USER_AGENT
from lbbridge.shared.identity import CREDENTIAL_CHECK as OLD_NAME

ROOT = Path(__file__).resolve().parents[2]


def test_ping_reports_the_server_type(sync_service):
    assert body(get(sync_service, "ping"))["type"] == "lbbridge"
    answer = get(sync_service, "ping", f="xml")
    assert fromstring(answer.content).attrib["type"] == "lbbridge"


def test_no_web_page_shows_the_old_name(sync_service):
    client = sync_service[0]
    pages = {"/login": client.get("/login")}
    login(client)
    queue = ["/", "/assets/favicon.svg"]
    while queue:
        path = queue.pop()
        if path not in pages:
            pages[path] = client.get(path)
            queue += re.findall(
                r'href="(/(?!assets)[^"?#]*)', pages[path].text
            )
    assert {"/", "/admin", "/playlists", "/library", "/mixes"} <= set(pages)
    for path, page in pages.items():
        assert page.status_code == 200, path
        assert OLD_NAME not in page.text.lower(), path
        assert "lbbridge" in page.text, path


def test_the_http_api_is_titled_lbbridge(sync_service):
    assert sync_service[1].title == "lbbridge"


def test_the_user_agent_names_the_package_and_its_version():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    assert project["name"] == "lbbridge"
    assert USER_AGENT == (
        f"lbbridge/{project['version']} (https://github.com/r0m41q/lastbridge)"
    )
