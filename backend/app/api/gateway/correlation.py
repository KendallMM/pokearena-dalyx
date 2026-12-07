"""API Gateway, mensaje 7: asigna la correlación antes de llegar a la API.

El mismo identificador acompaña los errores 503 y 401 de los mensajes 14 y 20,
para relacionar lo que ve el jugador con la solicitud atendida por el backend.
Este middleware también escribe una línea de acceso por solicitud y atiende los
errores inesperados dentro del contexto de la correlación, de modo que el log del
500 lleva el mismo identificador que la respuesta.
"""

import logging
import re
import uuid
from collections.abc import Callable
from time import perf_counter

from starlette.requests import Request
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.observability.logging import correlation_id_var

CORRELATION_HEADER = "X-Correlation-ID"
# Formato aceptado: letras, números, punto, guion y guion bajo, hasta 64 caracteres.
# Un valor que no cumple se reemplaza por uno nuevo; la solicitud nunca se rechaza.
VALID_CORRELATION_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
# Rutas que se consultan constantemente: su línea de acceso va en DEBUG.
POLLED_ROUTES = {("GET", "/v1/busquedas/actual"), ("GET", "/health")}

logger = logging.getLogger(__name__)

ErrorHandler = Callable[[Request, Exception], Response]


def resolve_correlation_id(raw: bytes | None) -> str:
    """Usa el identificador recibido si es válido; si no, genera uno nuevo."""
    candidate = (raw or b"").decode("latin-1")
    if VALID_CORRELATION_ID.fullmatch(candidate):
        return candidate
    return uuid.uuid4().hex


def _route_path(scope: Scope, status_code: int | None = None) -> str:
    """Devuelve solo la plantilla de una ruta resuelta."""
    route = scope.get("route")
    path = getattr(route, "path", None)
    methods = getattr(route, "methods", None)
    # El router puede dejar una coincidencia parcial al responder 405.
    if status_code == 405 or (
        methods is not None and scope.get("method") not in methods
    ):
        return "<unmatched>"
    return path if isinstance(path, str) else "<unmatched>"


class CorrelationIdMiddleware:
    """Toma el identificador de la solicitud o crea uno, y lo devuelve en la
    respuesta."""

    def __init__(self, app: ASGIApp, on_error: ErrorHandler | None = None) -> None:
        # on_error recibe las excepciones que se escapan de FastAPI, para responder
        # con el contrato de error sin salir del contexto de esta solicitud.
        self.app = app
        self.on_error = on_error

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        name = CORRELATION_HEADER.lower().encode()
        incoming = next((value for key, value in scope["headers"] if key == name), None)
        correlation_id = resolve_correlation_id(incoming)
        state = scope.setdefault("state", {})
        state["correlation_id"] = correlation_id
        token = correlation_id_var.set(correlation_id)
        started = perf_counter()
        status: dict[str, int] = {}

        async def send_with_header(message: Message) -> None:
            if message["type"] == "http.response.start":
                status["code"] = message["status"]
                headers_list = message.setdefault("headers", [])
                # Los errores ya lo traen; no se repite.
                if not any(key.lower() == name for key, _ in headers_list):
                    headers_list.append((name, correlation_id.encode()))
            await send(message)

        try:
            try:
                await self.app(scope, receive, send_with_header)
            except Exception as exc:
                # Con la respuesta ya iniciada no se puede responder otra cosa.
                if self.on_error is None or "code" in status:
                    raise
                response = self.on_error(Request(scope), exc)
                await response(scope, receive, send_with_header)
            self._log_access(scope, status.get("code", 500), started)
        finally:
            correlation_id_var.reset(token)

    @staticmethod
    def _log_access(scope: Scope, status_code: int, started: float) -> None:
        """Una línea por solicitud: método, ruta, estado y duración, sin la query
        string."""
        method = scope.get("method", "")
        path = _route_path(scope, status_code)
        context: dict[str, object] = {
            "event": "http_request_completed",
            "method": method,
            "path": path,
            "status_code": status_code,
            "duration_ms": round((perf_counter() - started) * 1000, 1),
        }
        user_id = scope.get("state", {}).get("user_id")
        if user_id:
            context["user_id"] = user_id
        level = logging.DEBUG if (method, path) in POLLED_ROUTES else logging.INFO
        logger.log(level, "Solicitud completada", extra={"context": context})
