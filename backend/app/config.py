from functools import lru_cache
from pathlib import Path
from typing import Literal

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
    session_secret: SecretStr = Field(min_length=32)
    session_days: int = Field(default=30, ge=1, le=90)

    @field_validator("app_origin")
    @classmethod
    def validate_origins(cls, value: str) -> str:
        origins = [item.strip().rstrip("/") for item in value.split(",") if item.strip()]
        if not origins or any(
            not item.startswith(("https://", "http://127.0.0.1:", "http://localhost:"))
            for item in origins
        ):
            raise ValueError(
                "APP_ORIGIN deve conter origens HTTPS, localhost ou 127.0.0.1 explícitas"
            )
        return ",".join(origins)

    @property
    def allowed_origins(self) -> tuple[str, ...]:
        return tuple(self.app_origin.split(","))


@lru_cache
def get_settings() -> Settings:
    return Settings()
