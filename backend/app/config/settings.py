"""Configuración de la aplicación, leída desde variables de entorno.

Los secretos (JWT_SECRET y la contraseña de MySQL) vienen de Azure Key Vault
cuando KEY_VAULT_URL tiene valor. Ver app/config/key_vault.py.
"""

from functools import lru_cache
from typing import Any

from pydantic import Field, field_validator, model_validator
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)
from sqlalchemy.engine import make_url

from app.config.key_vault import KeyVaultSettingsSource


class Settings(BaseSettings):
    """Valores de configuración. Ningún secreto va en el código."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    environment: str = "development"

    # Dirección del vault con los secretos. No es un secreto. Vacía: se usan las
    # variables de entorno.
    key_vault_url: str | None = None

    # Sin contraseña: se agrega desde mysql_password (vault o entorno).
    mysql_url: str
    mysql_password: str | None = None
    mongo_url: str
    mongo_database: str = "pokearena"
    redis_url: str

    jwt_secret: str = Field(min_length=32)
    # Los algoritmos permitidos los define el servidor, no la cabecera del token.
    jwt_algorithms: list[str] = Field(default_factory=lambda: ["HS256"])
    jwt_issuer: str = "pokearena"
    jwt_audience: str = "pokearena-admin"
    jwt_expiration_minutes: int = Field(default=15, ge=1, le=60)

    google_client_id: str = ""
    google_timeout_seconds: float = Field(default=5, gt=0, le=30)
    login_challenge_seconds: int = Field(default=300, ge=60, le=600)
    public_app_url: str = "http://localhost:5173"
    # Espera del planificador entre reintentos de una colección inicial pendiente.
    # Las cartas y cubos iniciales son reglas del juego, no configuración.
    initial_collection_retry_seconds: int = Field(default=60, ge=1)

    # Tiempo que se conserva la respuesta de una operación ya registrada.
    idempotency_ttl_seconds: int = 86400

    # Logging. Si LOG_LEVEL está vacío, el nivel depende del ambiente:
    # development=DEBUG, qa=INFO, production=WARNING.
    log_level: str | None = None

    # Tarea automática de miniaturas (ADR-002). Los valores finales los fija el ADR
    # de tareas automáticas.
    scheduler_enabled: bool = True
    match_events_interval_seconds: float = Field(default=5, gt=0)
    matchmaking_interval_seconds: float = Field(default=2, gt=0)
    search_expiry_interval_seconds: float = Field(default=10, gt=0)
    search_inactivity_seconds: int = Field(default=15, ge=1)
    search_request_limit: int = Field(default=30, ge=1)
    search_request_window_seconds: int = Field(default=60, ge=1)
    thumbnail_interval_seconds: float = 5
    thumbnail_batch_size: int = 20
    thumbnail_lease_seconds: int = (
        120  # cuánto tiempo "reserva" una instancia una carta
    )
    thumbnail_retry_delay_seconds: int = 60  # espera antes de reintentar una carta

    @field_validator("key_vault_url", "mysql_password", mode="before")
    @classmethod
    def empty_is_missing(cls, value: Any) -> Any:
        """Una variable vacía en Compose o .env equivale a no definirla."""
        return None if isinstance(value, str) and not value.strip() else value

    @model_validator(mode="after")
    def add_mysql_password(self) -> "Settings":
        """Agrega la contraseña a la URL de MySQL, que se guarda sin ella."""
        if self.mysql_password:
            url = make_url(self.mysql_url).set(password=self.mysql_password)
            self.mysql_url = url.render_as_string(hide_password=False)
        return self

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """Orden de prioridad: argumentos, Key Vault, entorno y .env."""
        vault_url = env_settings().get("key_vault_url") or dotenv_settings().get(
            "key_vault_url"
        )
        vault = (
            (KeyVaultSettingsSource(settings_cls, vault_url),)
            if isinstance(vault_url, str) and vault_url.strip()
            else ()
        )
        return (
            init_settings,
            *vault,
            env_settings,
            dotenv_settings,
            file_secret_settings,
        )


@lru_cache
def get_settings() -> Settings:
    """Devuelve una única instancia de la configuración."""
    return Settings()
