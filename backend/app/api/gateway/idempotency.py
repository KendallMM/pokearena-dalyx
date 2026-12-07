"""Idempotencia: una operación repetida devuelve la respuesta guardada."""

import logging
from dataclasses import dataclass
from typing import Any

from fastapi import Depends, FastAPI, Header, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

from app.api.gateway.authentication import require_content_admin, require_player
from app.business.identity_access.roles import Actor
from app.business.shared.errors import ServiceUnavailableError, ValidationFailedError
from app.business.shared.ports import IdempotencyStore, StoredResponse

logger = logging.getLogger(__name__)

IDEMPOTENCY_HEADER = "Idempotency-Key"
REPLAY_HEADER = "Idempotent-Replayed"
MAX_KEY_LENGTH = 128


class IdempotentReplay(Exception):
    """La operación ya fue registrada: se devuelve su respuesta guardada."""

    def __init__(self, stored: StoredResponse, *, no_store: bool = False) -> None:
        super().__init__("Operación ya registrada")
        self.stored = stored
        self.no_store = no_store


@dataclass
class IdempotencyContext:
    """Permite al endpoint responder y guardar la respuesta de la operación."""

    store: IdempotencyStore
    key: str
    ttl_seconds: int

    def respond(self, status_code: int, body: Any) -> JSONResponse:
        """Guarda la respuesta junto al identificador y la devuelve."""
        payload = jsonable_encoder(body)
        try:
            self.store.save(
                self.key, StoredResponse(status_code, payload), self.ttl_seconds
            )
        except ServiceUnavailableError:
            # La operación ya se completó; un reintento con la misma clave la
            # repetiría (riesgo aceptado en ADR-004). El 503 lo registra el gateway.
            logger.warning(
                "La operación se completó, pero no se guardó su respuesta",
                extra={
                    "context": {
                        "event": "idempotency_store_failed_after_commit",
                        "status_code": status_code,
                    }
                },
            )
            raise
        return JSONResponse(status_code=status_code, content=payload)


def get_idempotency_store(request: Request) -> IdempotencyStore:
    """Obtiene la caché compartida armada al iniciar la aplicación."""
    return request.app.state.idempotency_store


def idempotency_context(
    request: Request,
    actor: Actor = Depends(require_content_admin),
    store: IdempotencyStore = Depends(get_idempotency_store),
    operation_id: str | None = Header(default=None, alias=IDEMPOTENCY_HEADER),
) -> IdempotencyContext:
    """Busca el identificador de operación. Va después de verificar sesión y rol."""
    return _open_context(request, actor, store, operation_id)


def player_idempotency_context(
    request: Request,
    actor: Actor = Depends(require_player),
    store: IdempotencyStore = Depends(get_idempotency_store),
    operation_id: str | None = Header(default=None, alias=IDEMPOTENCY_HEADER),
) -> IdempotencyContext:
    """Igual que idempotency_context, para operaciones del jugador."""
    return _open_context(request, actor, store, operation_id)


def _open_context(
    request: Request,
    actor: Actor,
    store: IdempotencyStore,
    operation_id: str | None,
) -> IdempotencyContext:
    if not operation_id or len(operation_id) > MAX_KEY_LENGTH:
        raise ValidationFailedError(
            "Falta el identificador de operación o es demasiado largo.",
            field=IDEMPOTENCY_HEADER,
        )
    # La clave incluye usuario, método y ruta: dos usuarios no se pisan.
    key = f"{actor.user_id}:{request.method}:{request.url.path}:{operation_id}"
    stored = store.get(key)
    if stored is not None:
        # Nunca la clave en claro: la línea de acceso ya identifica la solicitud.
        logger.info(
            "Operación repetida; se devuelve la respuesta guardada",
            extra={
                "context": {
                    "event": "idempotent_replay",
                    "user_id": actor.user_id,
                    "status_code": stored.status_code,
                }
            },
        )
        raise IdempotentReplay(stored)
    return IdempotencyContext(
        store=store,
        key=key,
        ttl_seconds=request.app.state.settings.idempotency_ttl_seconds,
    )


def _replay_handler(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, IdempotentReplay)
    headers = {REPLAY_HEADER: "true"}
    if exc.no_store:
        headers["Cache-Control"] = "no-store"
    return JSONResponse(
        status_code=exc.stored.status_code,
        content=exc.stored.body,
        headers=headers,
    )


def register_idempotency_handler(app: FastAPI) -> None:
    """Registra la respuesta para solicitudes repetidas."""
    app.add_exception_handler(IdempotentReplay, _replay_handler)
