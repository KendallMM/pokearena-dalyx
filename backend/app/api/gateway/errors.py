"""Contrato de error único: todas las respuestas de error tienen la misma forma.

Registra en WARNING los fallos de dependencias, los rechazos de autenticación
y los límites de solicitudes. Cada excepción inesperada se registra una vez
en ERROR con el identificador de correlación de la respuesta. El log de acceso
cubre los demás errores de dominio.
"""

import logging
import uuid
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.api.gateway.correlation import CORRELATION_HEADER, _route_path
from app.business.shared.errors import (
    BotMatchUnavailableError,
    ConflictError,
    DomainError,
    IdentityProviderUnavailableError,
    NotAuthenticatedError,
    NotFoundError,
    PermissionDeniedError,
    RateLimitError,
    ServiceUnavailableError,
    ValidationFailedError,
)
from app.observability.logging import correlation_id_var

logger = logging.getLogger(__name__)


class ErrorResponse(BaseModel):
    """Forma de toda respuesta de error de la API."""

    code: str
    message: str
    field: str | None = None
    correlation_id: str | None = None


# Respuestas de error que documenta OpenAPI en los endpoints de administración.
AUTH_ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorResponse, "description": "Usuario no autenticado."},
    403: {"model": ErrorResponse, "description": "Usuario sin permiso."},
}
ADMIN_ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {"model": ErrorResponse, "description": "Dato o requisito incumplido."},
    **AUTH_ERROR_RESPONSES,
}
CONFLICT_RESPONSE: dict[int | str, dict[str, Any]] = {
    409: {
        "model": ErrorResponse,
        "description": "La operación choca con el estado actual.",
    },
}

NOT_FOUND_RESPONSE: dict[int | str, dict[str, Any]] = {
    404: {"model": ErrorResponse, "description": "El recurso no existe."},
}
INTERNAL_ERROR_RESPONSE: dict[int | str, dict[str, Any]] = {
    500: {"model": ErrorResponse, "description": "Error inesperado."},
}
UNAVAILABLE_RESPONSE: dict[int | str, dict[str, Any]] = {
    503: {"model": ErrorResponse, "description": "Dependencia no disponible."},
}

# Gateway, mensajes 14 y 20: distingue dependencia indisponible (503) de identidad
# rechazada (401). El negocio comunica errores; esta capa decide su respuesta HTTP.
STATUS_BY_ERROR: list[tuple[type[DomainError], int]] = [
    (ServiceUnavailableError, 503),
    (NotAuthenticatedError, 401),
    (PermissionDeniedError, 403),
    (ValidationFailedError, 400),
    (NotFoundError, 404),
    (ConflictError, 409),
    (RateLimitError, 429),
]

# Errores HTTP de enrutamiento (ruta o método inexistente) con el mismo contrato.
HTTP_ERROR_CODES: dict[int, tuple[str, str]] = {
    404: ("not_found", "El recurso no existe."),
    405: ("method_not_allowed", "El método no está permitido para este recurso."),
}
# Para cualquier otro estado que lance Starlette (por ejemplo, un formulario que
# no se pudo leer). Sale con el mismo formato, aunque con un código genérico.
GENERIC_HTTP_ERROR = ("http_error", "No se pudo procesar la solicitud.")

# Módulo raíz de la causa → dependencia que falló (para context.dependency).
DEPENDENCY_BY_MODULE = {
    "sqlalchemy": "mysql",
    "pymysql": "mysql",
    "pymongo": "mongodb",
    "bson": "mongodb",
    "redis": "redis",
}

# Descripción del 400 en el OpenAPI de las rutas que antes anunciaban un 422.
VALIDATION_DESCRIPTION = "Dato de entrada inválido."


def _correlation_id(request: Request) -> str | None:
    return getattr(request.state, "correlation_id", None)


def _ensure_correlation_id(request: Request) -> str:
    """El identificador de la solicitud. Si el error ocurrió antes del middleware de
    correlación (por ejemplo, en un middleware externo), se crea uno: el cuerpo y la
    cabecera X-Correlation-ID siempre llevan el mismo valor."""
    correlation_id = _correlation_id(request)
    if not correlation_id:
        correlation_id = uuid.uuid4().hex
        request.state.correlation_id = correlation_id
    return correlation_id


def _request_context(request: Request) -> dict[str, Any]:
    context: dict[str, Any] = {
        "method": request.method,
        "path": _route_path(request.scope),
    }
    # El jugador ya identificado por el gateway, si lo hay (nunca correo ni nombre).
    user_id = getattr(request.state, "user_id", None)
    if user_id:
        context["user_id"] = user_id
    return context


def _error_response(
    request: Request,
    status_code: int,
    code: str,
    message: str,
    field: str | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    """Única forma de construir una respuesta de error: ErrorResponse + cabeceras."""
    correlation_id = _ensure_correlation_id(request)
    body = ErrorResponse(
        code=code, message=message, field=field, correlation_id=correlation_id
    )
    response_headers = dict(headers or {})
    response_headers[CORRELATION_HEADER] = correlation_id
    return JSONResponse(
        status_code=status_code, content=body.model_dump(), headers=response_headers
    )


def infer_dependency(exc: DomainError) -> str | None:
    """Dependencia caída según el error o el módulo de su causa, si se puede saber."""
    if isinstance(exc, IdentityProviderUnavailableError):
        return "google"
    cause = exc.__cause__
    if cause is None:
        return None
    root_module = type(cause).__module__.split(".")[0]
    return DEPENDENCY_BY_MODULE.get(root_module)


def _log_domain_error(request: Request, exc: DomainError, status_code: int) -> None:
    """Registra solo los errores de dominio que interesan en operación: 503, 401 y
    429. Los demás 4xx ya quedan en la línea de acceso de la solicitud."""
    if isinstance(exc, BotMatchUnavailableError):
        return  # Matchmaking ya registró el fallo con el contexto de la búsqueda.
    context = {**_request_context(request), "error_code": exc.code}
    if status_code == 503:
        # Solo el tipo de la causa: su mensaje puede llevar SQL o parámetros.
        context["event"] = "dependency_unavailable"
        context["cause_type"] = (
            type(exc.__cause__).__name__ if exc.__cause__ is not None else None
        )
        dependency = infer_dependency(exc)
        if dependency:
            context["dependency"] = dependency
        logger.warning("Dependencia no disponible", extra={"context": context})
    elif status_code == 401 and isinstance(exc, NotAuthenticatedError):
        context["event"] = "authentication_rejected"
        context["reason"] = exc.reason
        logger.warning("Autenticación rechazada", extra={"context": context})
    elif status_code == 429 and isinstance(exc, RateLimitError):
        context["event"] = "rate_limited"
        context["retry_after_seconds"] = exc.retry_after_seconds
        logger.warning("Límite de solicitudes superado", extra={"context": context})


def _domain_error_handler(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, DomainError)
    for error_type, status_code in STATUS_BY_ERROR:
        if isinstance(exc, error_type):
            _log_domain_error(request, exc, status_code)
            headers: dict[str, str] = {}
            if status_code == 401:
                headers["WWW-Authenticate"] = "Bearer"
            if isinstance(exc, RateLimitError) and exc.retry_after_seconds:
                headers["Retry-After"] = str(exc.retry_after_seconds)
            return _error_response(
                request, status_code, exc.code, exc.message, exc.field, headers
            )
    logger.error(
        "Error de dominio sin respuesta HTTP definida",
        extra={"context": {**_request_context(request), "error_code": exc.code}},
    )
    return _internal_error(request)


def _validation_error_handler(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, RequestValidationError)
    errors = exc.errors()
    first = errors[0] if errors else {}
    error_type = first.get("type", "")
    if error_type == "json_invalid":
        # La ubicación de este error es la posición del carácter, no un campo.
        return _error_response(request, 400, "validation_failed", INVALID_JSON_MESSAGE)
    loc = first.get("loc") or ()
    field = str(loc[-1]) if loc else None
    reason = validation_reason(error_type, first.get("ctx") or {})
    message = f"Valor inválido en {field}: {reason}" if field else reason
    return _error_response(request, 400, "validation_failed", message, field)


def validation_reason(error_type: str, ctx: dict[str, Any]) -> str:
    """Motivo en español. Nunca se usa el texto de pydantic: viene de una biblioteca
    y está en inglés."""
    template = VALIDATION_REASONS.get(error_type)
    if template is None:
        return GENERIC_VALIDATION_REASON
    try:
        return template.format(**ctx)
    except (KeyError, IndexError, ValueError):
        return GENERIC_VALIDATION_REASON


def _http_error_handler(request: Request, exc: Exception) -> JSONResponse:
    """Errores de enrutamiento de Starlette (404, 405) con el mismo contrato.

    Se conservan sus cabeceras, por ejemplo ``Allow`` en el 405.
    """
    assert isinstance(exc, StarletteHTTPException)
    code, message = HTTP_ERROR_CODES.get(exc.status_code, GENERIC_HTTP_ERROR)
    return _error_response(
        request, exc.status_code, code, message, headers=dict(exc.headers or {})
    )


# Motivos en español de los errores de formato de pydantic; los valores de ``ctx``
# son límites declarados en el propio código. Cualquier otro tipo usa el genérico.
VALIDATION_REASONS = {
    "int_parsing": "debe ser un número entero.",
    "int_from_float": "debe ser un número entero.",
    "int_type": "debe ser un número entero.",
    "float_parsing": "debe ser un número.",
    "float_type": "debe ser un número.",
    "bool_parsing": "debe ser true o false.",
    "bool_type": "debe ser true o false.",
    "missing": "es obligatorio.",
    "string_type": "debe ser un texto.",
    "string_too_short": "debe tener al menos {min_length} caracteres.",
    "string_too_long": "debe tener como máximo {max_length} caracteres.",
    "string_pattern_mismatch": "no tiene el formato esperado.",
    "too_short": "debe tener al menos {min_length} elementos.",
    "too_long": "debe tener como máximo {max_length} elementos.",
    "greater_than": "debe ser mayor que {gt}.",
    "greater_than_equal": "debe ser mayor o igual que {ge}.",
    "less_than": "debe ser menor que {lt}.",
    "less_than_equal": "debe ser menor o igual que {le}.",
    "literal_error": "debe ser uno de: {expected}.",
    "enum": "debe ser uno de: {expected}.",
    "uuid_parsing": "debe ser un identificador válido.",
    "uuid_type": "debe ser un identificador válido.",
    "list_type": "debe ser una lista.",
    "dict_type": "debe ser un objeto.",
    "model_attributes_type": "debe ser un objeto.",
    "model_type": "debe ser un objeto.",
    "extra_forbidden": "no está permitido.",
}
# Motivo cuando pydantic informa un tipo de error que no está en la tabla.
GENERIC_VALIDATION_REASON = "no tiene un formato válido."
INVALID_JSON_MESSAGE = "El cuerpo de la solicitud no es un JSON válido."


def _internal_error(request: Request) -> JSONResponse:
    return _error_response(
        request, 500, "internal_error", "Ocurrió un error inesperado."
    )


def handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
    """Registra el error una sola vez (ERROR con traceback) y responde 500.

    Lo invoca el middleware de correlación, dentro del contexto de la solicitud. Si
    se llega aquí por otra vía, se restablece la correlación desde request.state.
    """
    token = None
    correlation_id = _ensure_correlation_id(request)
    if correlation_id_var.get() is None:
        token = correlation_id_var.set(correlation_id)
    try:
        logger.error(
            "Error no controlado",
            exc_info=exc,
            extra={
                "context": {**_request_context(request), "event": "unhandled_error"}
            },
        )
    finally:
        if token is not None:
            correlation_id_var.reset(token)
    return _internal_error(request)


def handle_error(request: Request, exc: Exception) -> JSONResponse:
    """Punto único para cualquier excepción, venga de donde venga.

    Los errores de endpoints y dependencias llegan por los manejadores que registra
    FastAPI. Este despacho atiende los que se escapan de ese nivel (un middleware,
    por ejemplo): un error de dominio conserva su código y no se vuelve un 500.
    """
    if isinstance(exc, DomainError):
        return _domain_error_handler(request, exc)
    if isinstance(exc, RequestValidationError):
        return _validation_error_handler(request, exc)
    if isinstance(exc, StarletteHTTPException):
        return _http_error_handler(request, exc)
    return handle_unexpected_error(request, exc)


def register_error_handlers(app: FastAPI) -> None:
    """Registra la traducción de errores a respuestas HTTP."""
    app.add_exception_handler(DomainError, _domain_error_handler)
    app.add_exception_handler(RequestValidationError, _validation_error_handler)
    app.add_exception_handler(StarletteHTTPException, _http_error_handler)
    # Red de seguridad para lo que ocurre fuera del middleware de correlación.
    app.add_exception_handler(Exception, handle_error)
    document_validation_errors(app)


def document_validation_errors(app: FastAPI) -> None:
    """Alinea el 422 que genera FastAPI con el 400 que devuelve el gateway."""
    generate_openapi = app.openapi

    def openapi() -> dict[str, Any]:
        schema = generate_openapi()
        for operations in schema["paths"].values():
            for operation in operations.values():
                responses = operation.get("responses", {})
                if responses.pop("422", None) is not None:
                    responses.setdefault(
                        "400",
                        {
                            "description": VALIDATION_DESCRIPTION,
                            "content": responses["500"]["content"],
                        },
                    )
        components = schema.get("components", {}).get("schemas", {})
        components.pop("HTTPValidationError", None)
        components.pop("ValidationError", None)
        return schema

    app.openapi = openapi  # type: ignore[method-assign]
