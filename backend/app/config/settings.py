"""Configuración de la aplicación, leída desde variables de entorno."""

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Valores de configuración. Ningún secreto va en el código."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    environment: str = "development"

    mysql_url: str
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
    # Vida de cada copia local desde que se guarda; un acierto no la prolonga.
    # Los 5 s permiten reutilizarla entre consultas del frontend cada 3 s.
    # Este TTL no determina la inactividad del jugador: eso usa last_seen_at en SQL.
    # Se configura con SEARCH_CACHE_TTL_SECONDS; se exige un número finito > 0.
    search_cache_ttl_seconds: float = Field(default=5, gt=0, allow_inf_nan=False)
    # Límite de entradas por proceso, una por jugador. Al llenarse se expulsa
    # la menos recientemente usada (LRU); esto acota la cantidad de copias en RAM.
    # Se configura con SEARCH_CACHE_MAX_ENTRIES y debe permitir al menos una entrada.
    search_cache_max_entries: int = Field(default=1000, ge=1)
    thumbnail_interval_seconds: float = 5
    thumbnail_batch_size: int = 20
    thumbnail_lease_seconds: int = (
        120  # cuánto tiempo "reserva" una instancia una carta
    )
    thumbnail_retry_delay_seconds: int = 60  # espera antes de reintentar una carta


@lru_cache
def get_settings() -> Settings:
    """Devuelve una única instancia de la configuración."""
    # Este lru_cache evita releer la configuración; es independiente del caché
    # de búsquedas, cuyas entradas tienen TTL y se invalidan al cambiar de estado.
    return Settings()
