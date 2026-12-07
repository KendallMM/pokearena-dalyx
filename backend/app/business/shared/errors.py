"""Errores del dominio. La capa de API los traduce a respuestas HTTP."""


class DomainError(Exception):
    """Base de los errores de negocio."""

    code = "domain_error"

    def __init__(self, message: str, field: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.field = field


class NotAuthenticatedError(DomainError):
    """La solicitud no trae una sesión válida.

    ``reason`` es una categoría para los logs (por ejemplo, ``invalid_token``); nunca
    lleva el token ni datos del usuario.
    """

    code = "not_authenticated"

    def __init__(
        self,
        message: str,
        field: str | None = None,
        *,
        reason: str = "not_authenticated",
    ) -> None:
        super().__init__(message, field)
        self.reason = reason


class PermissionDeniedError(DomainError):
    """El usuario está autenticado pero no tiene permiso para la operación."""

    code = "permission_denied"


class ValidationFailedError(DomainError):
    """Un dato no cumple un requisito. Indica el campo afectado."""

    code = "validation_failed"


class RateLimitError(DomainError):
    """Se superó el límite de solicitudes. ``retry_after_seconds`` va en Retry-After."""

    code = "rate_limit_exceeded"

    def __init__(
        self,
        message: str,
        field: str | None = None,
        *,
        retry_after_seconds: int | None = None,
    ) -> None:
        super().__init__(message, field)
        self.retry_after_seconds = retry_after_seconds


class ConflictError(DomainError):
    """La operación choca con el estado actual (por ejemplo, un recurso agotado)."""

    code = "conflict"


class NotFoundError(DomainError):
    """El recurso pedido no existe."""

    code = "not_found"


class ServiceUnavailableError(DomainError):
    """Una dependencia no está disponible; la solicitud puede reintentarse."""

    code = "service_unavailable"


class IdentityProviderUnavailableError(ServiceUnavailableError):
    """No se puede verificar la identidad porque el proveedor no está disponible."""

    code = "identity_provider_unavailable"


class BotMatchUnavailableError(ServiceUnavailableError):
    """La partida contra el bot falló y matchmaking registró el diagnóstico."""
