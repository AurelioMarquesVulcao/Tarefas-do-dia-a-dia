import ipaddress
from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

CONFIG_FILE = Path.home() / ".config/rotina-da-casa/app.env"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=CONFIG_FILE, env_file_encoding="utf-8", extra="ignore"
    )

    app_env: Literal["development", "production"] = "production"
    mongodb_uri: SecretStr
    mongodb_db: str = "rotina_da_casa"
    app_timezone: str = "America/Sao_Paulo"
    app_origin: str
    tailnet_auto_login: bool = False
    session_secret: SecretStr = Field(min_length=32)
    session_days: int = Field(default=30, ge=1, le=90)

    @field_validator("app_origin")
    @classmethod
    def validate_origins(cls, value: str) -> str:
        origins = [item.strip().rstrip("/") for item in value.split(",") if item.strip()]

        def allowed(origin: str) -> bool:
            try:
                parsed = urlsplit(origin)
                host = parsed.hostname
                port = parsed.port
            except ValueError:
                return False
            if (
                not host
                or parsed.username
                or parsed.password
                or parsed.path
                or parsed.query
                or parsed.fragment
            ):
                return False
            if parsed.scheme == "https":
                return True
            if parsed.scheme != "http" or port is None:
                return False
            if host in {"127.0.0.1", "localhost"}:
                return True
            try:
                return ipaddress.ip_address(host) in ipaddress.ip_network("100.64.0.0/10")
            except ValueError:
                return False

        if not origins or any(not allowed(item) for item in origins):
            raise ValueError(
                "APP_ORIGIN aceita HTTPS, localhost explícito ou IPv4 Tailscale com porta"
            )
        return ",".join(origins)

    @property
    def allowed_origins(self) -> tuple[str, ...]:
        return tuple(self.app_origin.split(","))


@lru_cache
def get_settings() -> Settings:
    return Settings()
