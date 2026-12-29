import logging
import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from lastbridge.app import create_app
from lastbridge.config import Settings


def test_health_and_lifecycle(tmp_path: Path) -> None:
    app = create_app(Settings(_env_file=None, data_dir=tmp_path / "data"))
    assert not (tmp_path / "data").exists()
    with TestClient(app) as client:
        assert client.get("/health/live").json() == {"status": "alive"}
        assert client.get("/health/ready").status_code == 200
        assert client.get("/health/ready").json() == {"status": "ready"}
        assert (tmp_path / "data" / "cache").is_dir()
        assert (tmp_path / "data" / "saved").is_dir()
        assert not app.state.services.http_client.is_closed
    assert app.state.services.http_client.is_closed
    assert not app.state.ready


def test_readiness_before_startup(tmp_path: Path) -> None:
    unstarted = TestClient(
        create_app(Settings(_env_file=None, data_dir=tmp_path))
    )
    try:
        assert unstarted.get("/health/live").status_code == 200
        assert unstarted.get("/health/ready").status_code == 503
    finally:
        unstarted.close()


def test_storage_failure_prevents_readiness(tmp_path: Path) -> None:
    data_path = tmp_path / "not-a-directory"
    data_path.write_text("occupied")
    app = create_app(Settings(_env_file=None, data_dir=data_path))
    with pytest.raises(
        RuntimeError, match="Cannot initialize writable Lastbridge storage"
    ):
        with TestClient(app):
            pass
    assert not app.state.ready


def test_environment_overrides_dotenv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dotenv = tmp_path / ".env"
    dotenv.write_text("LASTBRIDGE_PORT=6000\nLASTBRIDGE_LOG_LEVEL=WARNING\n")
    monkeypatch.setenv("LASTBRIDGE_PORT", "7000")
    monkeypatch.delenv("LASTBRIDGE_LOG_LEVEL", raising=False)
    settings = Settings(_env_file=dotenv)
    assert settings.port == 7000
    assert settings.log_level == "WARNING"


@pytest.mark.parametrize("port", [0, 65536])
def test_invalid_port_rejected(port: int) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, port=port)


def test_jellyfin_scan_configuration_requires_url_and_key() -> None:
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            jellyfin_scan_url="http://jellyfin:8096/Library/Refresh",
        )
    settings = Settings(
        _env_file=None,
        jellyfin_scan_url="http://jellyfin:8096/Library/Refresh",
        jellyfin_api_key="test-api-key",
    )
    assert settings.jellyfin_scan_url.endswith("/Library/Refresh")


def test_metabrainz_settings_are_optional() -> None:
    settings = Settings(_env_file=None)
    assert settings.metabrainz_client_id == ""
    assert settings.metabrainz_client_secret.get_secret_value() == ""


@pytest.mark.parametrize(
    "client_id,secret",
    [("test-client-id", ""), ("", "test-client-secret-value")],
)
def test_metabrainz_settings_must_be_set_together(
    client_id: str, secret: str
) -> None:
    with pytest.raises(ValidationError) as error:
        Settings(
            _env_file=None,
            metabrainz_client_id=client_id,
            metabrainz_client_secret=secret,
        )
    message = str(error.value)
    assert "MetaBrainz client ID and client secret together" in message
    for value in (client_id, secret):
        if value:
            assert value not in message


@pytest.mark.parametrize(
    "client_id,secret",
    [
        ("test client id", "test-client-secret-value"),
        ("test-client-id", "test client secret value"),
        ("x" * 256, "test-client-secret-value"),
    ],
)
def test_invalid_metabrainz_settings_are_rejected_safely(
    client_id: str, secret: str
) -> None:
    with pytest.raises(ValidationError) as error:
        Settings(
            _env_file=None,
            metabrainz_client_id=client_id,
            metabrainz_client_secret=secret,
        )
    assert secret not in str(error.value)
    assert client_id not in str(error.value)


def test_metabrainz_secret_is_redacted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "test-client-secret-value"
    monkeypatch.setenv("LASTBRIDGE_METABRAINZ_CLIENT_ID", "test-client-id")
    monkeypatch.setenv("LASTBRIDGE_METABRAINZ_CLIENT_SECRET", secret)
    settings = Settings(_env_file=None)
    assert settings.metabrainz_client_id == "test-client-id"
    assert settings.metabrainz_client_secret.get_secret_value() == secret
    assert secret not in repr(settings)
    assert secret not in str(settings)
    assert secret not in settings.model_dump_json()


def test_invalid_config_does_not_log_input(tmp_path: Path) -> None:
    environment = os.environ | {
        "LASTBRIDGE_PORT": "credential-like-test-value"
    }
    result = subprocess.run(
        [sys.executable, "-m", "lastbridge"],
        env=environment,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 2
    assert "Invalid configuration" in result.stderr
    assert "credential-like-test-value" not in result.stderr + result.stdout


def test_requests_do_not_log_credentials(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="lastbridge")
    with TestClient(
        create_app(Settings(_env_file=None, data_dir=tmp_path))
    ) as client:
        response = client.get(
            "/rest/ping.view?u=alice&p=test-password&t=test-token",
            headers={"Authorization": "Bearer test-bearer"},
        )
        assert response.status_code == 200
        assert 'code="43"' in response.text
    application_messages = "\n".join(
        record.getMessage()
        for record in caplog.records
        if record.name.startswith("lastbridge")
    )
    for secret in ("test-password", "test-token", "test-bearer"):
        assert secret not in application_messages


@pytest.mark.parametrize("client_id", ["", "private invalid id"])
def test_invalid_metabrainz_environment_does_not_log_credentials(
    tmp_path, client_id
):
    secret = "private-client-secret"
    result = subprocess.run(
        [sys.executable, "-m", "lastbridge"],
        env=os.environ
        | {
            "LASTBRIDGE_METABRAINZ_CLIENT_ID": client_id,
            "LASTBRIDGE_METABRAINZ_CLIENT_SECRET": secret,
        },
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 2
    assert "Invalid configuration" in result.stderr
    assert secret not in result.stderr + result.stdout
    assert "private invalid id" not in result.stderr + result.stdout
