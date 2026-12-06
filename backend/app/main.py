"""Punto de entrada de la API."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api.gateway.errors import INTERNAL_ERROR_RESPONSE, UNAVAILABLE_RESPONSE

from app.api.gateway.install import install_gateway
from app.api.routers import player_matches
from app.api.routers.admin import card_search, cards, locations, references
from app.api.routers import player, player_catalog, player_decks, player_searches
from app.composition import Container, build_container
from app.config.settings import get_settings
from app.observability.logging import configure_logging


def create_app(container: Container | None = None) -> FastAPI:
    """Crea la aplicación. En pruebas se puede pasar un contenedor propio."""
    container = container or build_container(get_settings())
    settings = container.settings
    configure_logging(settings.log_level, environment=settings.environment)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        # El planificador corre en su propio hilo, aparte de las solicitudes.
        schedulers = [
            scheduler
            for scheduler in (container.scheduler, container.matchmaking_scheduler)
            if scheduler is not None
        ]
        for scheduler in schedulers:
            scheduler.start()
        try:
            yield
        finally:
            for scheduler in reversed(schedulers):
                scheduler.stop()

    app = FastAPI(
        title="PokeArena API",
        version="0.1.0",
        lifespan=lifespan,
        responses=INTERNAL_ERROR_RESPONSE,
    )
    app.state.settings = container.settings
    app.state.token_validator = container.token_validator
    app.state.idempotency_store = container.idempotency_store
    app.state.reference_service = container.reference_service
    app.state.card_service = container.card_service
    app.state.location_service = container.location_service
    app.state.card_search_service = container.card_search_service
    app.state.session_service = container.session_service
    app.state.initial_collection_service = container.initial_collection_service
    app.state.catalog_browser = container.catalog_browser
    app.state.deck_service = container.deck_service
    app.state.players = container.players
    app.state.login_challenges = container.login_challenges
    app.state.token_issuer = container.token_issuer
    app.state.elo_queue = container.elo_queue
    app.state.match_service = container.match_service
    app.state.search_limiter = container.search_limiter
    install_gateway(app)
    for routes in (
        references,
        cards,
        card_search,
        locations,
        player,
        player_catalog,
        player_decks,
        player_searches,
        player_matches,
    ):
        app.include_router(routes.router, responses=UNAVAILABLE_RESPONSE)

    @app.get("/health", tags=["Operación"], summary="Estado del servicio")
    def health() -> dict[str, str]:
        """Indica que el servicio está en ejecución."""
        return {"status": "ok"}

    return app
