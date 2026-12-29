import re
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

METABRAINZ_VALUE = re.compile(r"[\x21-\x7e]{1,255}\Z")
OLD_PREFIX = "LASTBRIDGE_"


class OldSettings(Exception):
    """Settings under the project's old name are set.

    The message names them and never holds their values.
    """


def refuse_old_settings(names):
    found = sorted(
        {n.upper() for n in names if n.upper().startswith(OLD_PREFIX)}
    )
    if not found:
        return
    lines = [f"lbbridge does not start while {OLD_PREFIX} settings are set:"]
    for name in found:
        setting = name.removeprefix(OLD_PREFIX)
        lines.append(
            f"  remove {name} (Last.fm is no longer used)"
            if setting.startswith("LASTFM_")
            else f"  rename {name} to LBBRIDGE_{setting}"
        )
    raise OldSettings("\n".join(lines))


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="LBBRIDGE_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
    )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls,
        init_settings,
        env_settings,
        dotenv_settings,
        file_secret_settings,
    ):
        # An old name would otherwise be ignored and the server would start
        # on defaults, for example with an empty data directory.
        refuse_old_settings(
            [*env_settings.env_vars, *dotenv_settings.env_vars]
        )
        return (
            init_settings,
            env_settings,
            dotenv_settings,
            file_secret_settings,
        )

    host: str = Field(default="127.0.0.1", min_length=1)
    port: int = Field(default=5274, ge=1, le=65535)
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = (
        "INFO"
    )
    data_dir: Path = Path("data")
    public_url: str = "http://127.0.0.1:5274"
    # These are deployment ceilings. The Administrator may choose lower
    # runtime values in the web UI, but never higher ones.
    audio_cache_bytes: int = Field(default=1_000_000_000, ge=2_097_152)
    audio_file_max_bytes: int = Field(default=67_108_864, ge=1_048_576)
    audio_free_reserve_bytes: int = Field(default=268_435_456, ge=0)
    mix_refresh_hours: int = Field(default=24, ge=1, le=8760)
    mix_inactive_days: int = Field(default=7, ge=1, le=3650)
    # One mix song lookup starts at most this often, for the whole server.
    mix_lookup_seconds: int = Field(default=120, ge=10, le=3600)
    metabrainz_client_id: str = ""
    metabrainz_client_secret: SecretStr = Field(
        default=SecretStr(""), repr=False
    )
    jellyfin_scan_url: str = ""
    jellyfin_api_key: SecretStr = Field(default=SecretStr(""), repr=False)

    @field_validator("metabrainz_client_id")
    @classmethod
    def validate_metabrainz_client_id(cls, value: str) -> str:
        if value and not METABRAINZ_VALUE.fullmatch(value):
            raise ValueError(
                "MetaBrainz client ID must be printable ASCII without spaces"
            )
        return value

    @field_validator("metabrainz_client_secret")
    @classmethod
    def validate_metabrainz_client_secret(cls, value: SecretStr) -> SecretStr:
        raw = value.get_secret_value()
        if raw and not METABRAINZ_VALUE.fullmatch(raw):
            raise ValueError(
                "MetaBrainz client secret must be printable ASCII without "
                "spaces"
            )
        return value

    @model_validator(mode="after")
    def validate_metabrainz_pair(self):
        if bool(self.metabrainz_client_id) != bool(
            self.metabrainz_client_secret.get_secret_value()
        ):
            raise ValueError(
                "Set both MetaBrainz client ID and client secret together"
            )
        return self

    @field_validator("jellyfin_scan_url")
    @classmethod
    def validate_jellyfin_scan_url(cls, value: str) -> str:
        if not value:
            return value
        parsed = urlsplit(value)
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("jellyfin_scan_url must be an HTTP(S) URL")
        _ = parsed.port
        return value.rstrip("/")

    @model_validator(mode="after")
    def validate_jellyfin_pair(self):
        if bool(self.jellyfin_scan_url) != bool(
            self.jellyfin_api_key.get_secret_value()
        ):
            raise ValueError("Set both Jellyfin scan URL and Jellyfin API key")
        return self

    @field_validator("public_url")
    @classmethod
    def validate_public_url(cls, value: str) -> str:
        parsed = urlsplit(value)
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("public_url must be an HTTP(S) origin")
        _ = parsed.port  # Validate the port without trusting proxy headers.
        return value.rstrip("/")
