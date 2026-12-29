"""Settings under the project's old name stop startup, naming them only."""

import importlib.util
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from lbbridge.config import Settings

ROOT = Path(__file__).resolve().parents[2]
COMPOSE_FILES = ("docker-compose.yml", "docker-compose.server.yml")
# Read by Docker Compose only, never by the server.
COMPOSE_ONLY = {
    "LBBRIDGE_DATA_DIR_HOST",
    "LBBRIDGE_SAVED_AUDIO_DIR_HOST",
    "LBBRIDGE_DOCKER_NETWORK",
}


def start(directory, *arguments, settings=None):
    return subprocess.run(
        [sys.executable, "-m", *arguments],
        cwd=directory,
        env=os.environ
        | {"LBBRIDGE_DATA_DIR": str(directory / "data")}
        | (settings or {}),
        input="",
        capture_output=True,
        text=True,
        timeout=10,
    )


@pytest.mark.parametrize(
    "command",
    [("lbbridge",), ("lbbridge.manage", "bootstrap-admin", "admin")],
    ids=["server", "admin-command"],
)
def test_an_old_environment_stops_startup_without_showing_values(
    tmp_path, command
):
    result = start(
        tmp_path,
        *command,
        settings={
            "LASTBRIDGE_PUBLIC_URL": "https://private-old-url.example",
            "LASTBRIDGE_LASTFM_API_KEY": "private-old-key",
        },
    )
    output = result.stdout + result.stderr
    assert result.returncode == 2, output
    assert "rename LASTBRIDGE_PUBLIC_URL to LBBRIDGE_PUBLIC_URL" in output
    assert "remove LASTBRIDGE_LASTFM_API_KEY" in output
    assert "rename LASTBRIDGE_LASTFM_API_KEY" not in output
    assert "private-old" not in output
    assert "Traceback" not in output
    # Refused before any storage was created under the wrong settings.
    assert not (tmp_path / "data").exists()


def test_old_names_in_a_dotenv_file_stop_startup(tmp_path):
    # An empty value still counts, and names are matched in any case, as
    # settings are.
    (tmp_path / ".env").write_text(
        "LASTBRIDGE_JELLYFIN_SCAN_URL=\n"
        "lastbridge_port=private-old-port\n"
        "LBBRIDGE_LOG_LEVEL=INFO\n"
    )
    result = start(tmp_path, "lbbridge")
    output = result.stdout + result.stderr
    assert result.returncode == 2, output
    assert "LASTBRIDGE_JELLYFIN_SCAN_URL" in output
    assert "LASTBRIDGE_PORT" in output
    assert "private-old" not in output
    assert "LBBRIDGE_LOG_LEVEL" not in output


def test_the_example_and_deployment_files_use_the_new_names():
    Settings(_env_file=ROOT / ".env.example")
    known = {f"LBBRIDGE_{name.upper()}" for name in Settings.model_fields}
    known |= COMPOSE_ONLY
    for name in (".env.example", "Dockerfile", *COMPOSE_FILES):
        text = (ROOT / name).read_text()
        assert "LASTBRIDGE_" not in text, name
        used = set(re.findall(r"\bLBBRIDGE_[A-Z_]+", text))
        assert used and used <= known, (name, used - known)


def test_readme_commands_match_the_compose_service_and_package():
    readme = (ROOT / "README.md").read_text()
    commands = re.findall(
        r"^docker compose exec (\S+) \S+ -m (\S+) ", readme, re.MULTILINE
    )
    assert commands == [("lbbridge", "lbbridge.manage")]
    assert importlib.util.find_spec("lbbridge.manage")
    for name in COMPOSE_FILES:
        assert "services:\n  lbbridge:\n" in (ROOT / name).read_text()
    known = {f"LBBRIDGE_{name.upper()}" for name in Settings.model_fields}
    used = set(re.findall(r"\bLBBRIDGE_[A-Z_]+", readme))
    assert used and used <= known | COMPOSE_ONLY
