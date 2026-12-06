"""Piezas compartidas por las pruebas."""

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Callable

import jwt
import pytest
from fastapi import Depends
from fastapi.testclient import TestClient
from pydantic import BaseModel, Field

from app.api.gateway.authentication import TokenValidator
from app.api.gateway.errors import ADMIN_ERROR_RESPONSES
from app.api.gateway.idempotency import IdempotencyContext, idempotency_context
from app.composition import Container
from app.config.settings import Settings
from app.main import create_app
from app.observability.logging import JsonFormatter
from app.business.catalog.content.cards.card_service import CardService
from app.business.catalog.content.locations.location_service import LocationService
from app.business.catalog.references.reference_service import ReferenceService
from app.business.catalog.search.card_search_service import CardSearchService
from app.business.image_processing.image_processor import ImageProcessor
from tests.fakes import (
    FakeCardRepository,
    FakeCardSearchRepository,
    FakeClock,
    FakeImageStore,
    FakeLocationRepository,
    FakeReferenceRepository,
    InMemoryIdempotencyStore,
)

SECRET = "clave-de-prueba-de-al-menos-32-caracteres!!"


@pytest.fixture
def settings() -> Settings:
    return Settings(
        mysql_url="mysql+pymysql://u:p@localhost/db",
        mongo_url="mongodb://localhost:27017",
        redis_url="redis://localhost:6379/0",
        jwt_secret=SECRET,
    )


@pytest.fixture
def make_token(settings: Settings) -> Callable[..., str]:
    def _make(role: str | None = "content_admin", **overrides: object) -> str:
        claims: dict[str, object] = {
            "sub": "user-1",
            "iss": settings.jwt_issuer,
            "aud": settings.jwt_audience,
            "exp": datetime.now(timezone.utc) + timedelta(minutes=5),
        }
        if role is not None:
            claims["role"] = role
        claims.update(overrides)
        claims = {k: v for k, v in claims.items() if v is not None}
        return jwt.encode(claims, SECRET, algorithm="HS256")

    return _make


@pytest.fixture
def validator(settings: Settings) -> TokenValidator:
    return TokenValidator(
        SECRET, settings.jwt_algorithms, settings.jwt_issuer, settings.jwt_audience
    )


@pytest.fixture
def reference_repository() -> FakeReferenceRepository:
    return FakeReferenceRepository()


@pytest.fixture
def events() -> list[str]:
    return []


@pytest.fixture
def image_store(events: list[str]) -> FakeImageStore:
    return FakeImageStore(events)


@pytest.fixture
def card_repository(events: list[str]) -> FakeCardRepository:
    return FakeCardRepository(events)


@pytest.fixture
def location_repository(events: list[str]) -> FakeLocationRepository:
    return FakeLocationRepository(events)


@pytest.fixture
def card_search_repository() -> FakeCardSearchRepository:
    return FakeCardSearchRepository()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def card_service(
    reference_repository: FakeReferenceRepository,
    image_store: FakeImageStore,
    card_repository: FakeCardRepository,
    clock: FakeClock,
) -> CardService:
    return CardService(
        references=ReferenceService(reference_repository),
        image_processor=ImageProcessor(),
        image_store=image_store,
        cards=card_repository,
        clock=clock,
    )


@pytest.fixture
def location_service(
    reference_repository: FakeReferenceRepository,
    image_store: FakeImageStore,
    location_repository: FakeLocationRepository,
    clock: FakeClock,
) -> LocationService:
    return LocationService(
        references=ReferenceService(reference_repository),
        image_processor=ImageProcessor(),
        image_store=image_store,
        locations=location_repository,
        clock=clock,
    )


@pytest.fixture
def card_search_service(
    reference_repository: FakeReferenceRepository,
    card_search_repository: FakeCardSearchRepository,
    image_store: FakeImageStore,
) -> CardSearchService:
    return CardSearchService(
        references=ReferenceService(reference_repository),
        cards=card_search_repository,
        image_store=image_store,
    )


@pytest.fixture
def store() -> InMemoryIdempotencyStore:
    return InMemoryIdempotencyStore()


class _Payload(BaseModel):
    name: str = Field(min_length=1)
    cost: int = Field(ge=0, le=10)


@pytest.fixture
def handler_calls() -> list[str]:
    return []


@pytest.fixture
def client(
    settings: Settings,
    validator: TokenValidator,
    store: InMemoryIdempotencyStore,
    reference_repository: FakeReferenceRepository,
    card_service: CardService,
    location_service: LocationService,
    card_search_service: CardSearchService,
    handler_calls: list[str],
) -> TestClient:
    """Aplicación real con un endpoint de prueba protegido por el gateway."""
    app = create_app(
        Container(
            settings,
            validator,
            store,
            ReferenceService(reference_repository),
            card_service,
            location_service,
            card_search_service,
        )
    )

    @app.post("/test/things", status_code=202, responses=ADMIN_ERROR_RESPONSES)
    def create_thing(
        payload: _Payload, ctx: IdempotencyContext = Depends(idempotency_context)
    ):
        handler_calls.append(payload.name)
        return ctx.respond(202, {"id": len(handler_calls), "name": payload.name})

    @app.get("/test/boom")
    def boom() -> None:
        raise RuntimeError("fallo interno con datos sensibles")

    return TestClient(app, raise_server_exceptions=False)


class JsonLogCapture(logging.Handler):
    """Guarda cada registro ya formateado como JSON.

    Formatea al emitir, mientras la correlación de la solicitud o del job sigue activa.
    """

    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.lines: list[str] = []
        self.formatter = JsonFormatter()

    def emit(self, record: logging.LogRecord) -> None:
        # Se formatea en el momento, cuando el correlation_id todavía está activo.
        self.lines.append(self.format(record))

    @property
    def text(self) -> str:
        """Todo lo registrado como un solo texto, para buscar datos filtrados."""
        return "\n".join(self.lines)

    @property
    def entries(self) -> list[dict]:
        """Los registros ya convertidos a diccionario."""
        return [json.loads(line) for line in self.lines]

    def by_event(self, event: str) -> list[dict]:
        """Los registros con ese context.event, en el orden en que ocurrieron."""
        return [e for e in self.entries if e["context"].get("event") == event]

    def one(self, event: str) -> dict:
        """El único registro con ese context.event."""
        found = self.by_event(event)
        assert len(found) == 1, (
            event,
            [e["context"].get("event") for e in self.entries],
        )
        return found[0]

    def at_least(self, level: str) -> list[dict]:
        """Los registros de ese nivel o uno más grave (por ejemplo, WARNING y ERROR)."""
        order = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
        return [
            e for e in self.entries if order.index(e["level"]) >= order.index(level)
        ]

    def assert_hidden(self, *secrets: str) -> None:
        """Ningún registro contiene esos valores."""
        for secret in secrets:
            assert secret and secret not in self.text, secret


@pytest.fixture
def logs():
    """Captura los logs JSON de la prueba sin tocar los handlers de la aplicación."""
    capture = JsonLogCapture()
    root = logging.getLogger()
    previous_level = root.level
    root.addHandler(capture)
    root.setLevel(logging.DEBUG)
    yield capture
    root.removeHandler(capture)
    root.setLevel(previous_level)


def assert_error_response(response, status: int, code: str | None = None) -> dict:
    """ErrorResponse con los cuatro campos y el correlation_id de la cabecera."""
    assert response.status_code == status, response.text
    body = response.json()
    assert set(body) == {"code", "message", "field", "correlation_id"}
    assert body["correlation_id"] == response.headers["X-Correlation-ID"]
    if code is not None:
        assert body["code"] == code
    return body
