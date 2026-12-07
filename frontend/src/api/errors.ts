/** Error de una llamada a la API, con la forma única que devuelve el servidor. */
export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly field: string | null;
  readonly correlationId: string | null;

  constructor(
    status: number,
    code: string,
    message: string,
    field: string | null = null,
    correlationId: string | null = null,
  ) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.field = field;
    this.correlationId = correlationId;
  }

  /** No hay sesión: el servidor no sabe quién es el usuario. */
  get isNotAuthenticated(): boolean {
    return this.status === 401;
  }

  /** Hay sesión, pero el usuario no tiene permiso para la operación. */
  get isForbidden(): boolean {
    return this.status === 403;
  }

  /** La llamada no llegó al servidor (sin red, servidor caído). */
  get isNetworkError(): boolean {
    return this.status === 0;
  }

  /** Falla del servidor: conviene reintentar la misma operación. */
  get isServerError(): boolean {
    return this.status >= 500;
  }
}

/* Mensajes por tipo de error. Cada pantalla conserva su propio texto de
 * reintento; estos prefijos dicen qué pasó. */
export const NETWORK_ERROR_PREFIX = "Sin conexión con el servidor.";
export const SERVICE_UNAVAILABLE_PREFIX =
  "El servicio no está disponible por el momento.";

/** Agrega la referencia de la solicitud a un error 5xx, para reportarlo a soporte. */
export function withReference(message: string, error: unknown): string {
  if (error instanceof ApiError && error.isServerError && error.correlationId) {
    return `${message} Referencia: ${error.correlationId}`;
  }
  return message;
}

/**
 * Mensaje para un error de red o del servidor. `retryMessage` es el texto de la
 * pantalla (qué falló y si se puede reintentar sin duplicar).
 */
export function failureMessage(error: unknown, retryMessage: string): string {
  if (error instanceof ApiError) {
    if (error.isNetworkError) return `${NETWORK_ERROR_PREFIX} ${retryMessage}`;
    if (error.status === 503) {
      return withReference(`${SERVICE_UNAVAILABLE_PREFIX} ${retryMessage}`, error);
    }
    return withReference(retryMessage, error);
  }
  return retryMessage;
}
