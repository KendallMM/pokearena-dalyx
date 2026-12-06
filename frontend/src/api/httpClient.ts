import { ApiError } from "./errors";
import type { ApiErrorBody } from "./types";

export interface HttpResponse<T> {
  data: T;
  status: number;
  headers: Headers;
}

export interface HttpClient {
  /** GET que reutiliza la respuesta guardada cuando el servidor responde 304 (ETag). */
  getCached<T>(path: string): Promise<T>;
  /* GET de una respuesta JSON que cambia seguido, sin guardarla. */
  getJson<T>(path: string, cache?: RequestCache): Promise<T>;
  deleteJson<T>(path: string): Promise<T>;
  /* GET de un archivo, por ejemplo una imagen que pide sesión. */
  getBlob(path: string): Promise<Blob>;
  /** POST de un formulario con archivos. */
  postForm<T>(
    path: string,
    body: FormData,
    headers?: Record<string, string>,
  ): Promise<HttpResponse<T>>;
  /** POST JSON, incluido el intercambio público del token de Google. */
  postJson<T>(
    path: string,
    body: unknown,
    headers?: Record<string, string>,
  ): Promise<T>;
}

interface Options {
  /** Prefijo de todas las rutas. En desarrollo, Vite lo reenvía al backend. */
  baseUrl?: string;
  /** Token de la sesión actual, o null si no hay sesión. */
  getToken: () => string | null;
  fetchFn?: typeof fetch;
}

const NETWORK_MESSAGE =
  "No se pudo conectar con el servidor. Revisa tu conexión e inténtalo de nuevo.";

/** Cabecera que relaciona la solicitud con los logs del servidor. */
export const CORRELATION_HEADER = "X-Correlation-ID";

/** Identificador nuevo por solicitud: 32 caracteres hexadecimales, como el servidor. */
export function newCorrelationId(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID().replace(/-/g, "");
  }
  let id = "";
  for (let index = 0; index < 32; index += 1) {
    id += Math.floor(Math.random() * 16).toString(16);
  }
  return id;
}

/**
 * Cliente HTTP único de la interfaz: agrega la sesión, traduce los errores del
 * servidor a ApiError y maneja las consultas con ETag.
 */
export function createHttpClient({
  baseUrl = "/api",
  getToken,
  fetchFn,
}: Options): HttpClient {
  // Se resuelve al usarse, para que las pruebas puedan reemplazar fetch.
  const doFetch = (input: string, init: RequestInit) => (fetchFn ?? fetch)(input, init);
  const etagCache = new Map<string, { etag: string; data: unknown }>();

  function authHeaders(): Record<string, string> {
    const token = getToken();
    return token ? { Authorization: `Bearer ${token}` } : {};
  }

  async function send(path: string, init: RequestInit): Promise<Response> {
    const correlationId = newCorrelationId();
    const headers = {
      ...(init.headers as Record<string, string> | undefined),
      [CORRELATION_HEADER]: correlationId,
    };
    try {
      return await doFetch(`${baseUrl}${path}`, { ...init, headers });
    } catch {
      // Sin respuesta: la referencia es la que se envió, por si llegó al servidor.
      throw new ApiError(0, "network_error", NETWORK_MESSAGE, null, correlationId);
    }
  }

  async function toError(response: Response): Promise<ApiError> {
    let body: Partial<Record<keyof ApiErrorBody, unknown>> = {};
    try {
      const payload: unknown = await response.json();
      if (payload !== null && typeof payload === "object" && !Array.isArray(payload)) {
        body = payload as Record<string, unknown>;
      }
    } catch {
      // El cuerpo no es JSON (por ejemplo, un proxy): mensaje genérico según el estado.
    }
    return new ApiError(
      response.status,
      typeof body.code === "string" ? body.code : "unknown_error",
      typeof body.message === "string"
        ? body.message
        : "Ocurrió un error inesperado. Inténtalo de nuevo.",
      typeof body.field === "string" ? body.field : null,
      typeof body.correlation_id === "string"
        ? body.correlation_id
        : response.headers.get(CORRELATION_HEADER),
    );
  }

  async function get(path: string, cache?: RequestCache): Promise<Response> {
    const response = await send(path, {
      method: "GET",
      headers: authHeaders(),
      ...(cache && { cache }),
    });
    if (!response.ok) throw await toError(response);
    return response;
  }

  return {
    async postJson<T>(
      path: string,
      body: unknown,
      headers: Record<string, string> = {},
    ): Promise<T> {
      const response = await send(path, {
        method: "POST",
        headers: { ...authHeaders(), "Content-Type": "application/json", ...headers },
        body: JSON.stringify(body),
      });
      if (!response.ok) throw await toError(response);
      return (await response.json()) as T;
    },
    async getJson<T>(path: string, cache?: RequestCache): Promise<T> {
      return (await (await get(path, cache)).json()) as T;
    },

    async deleteJson<T>(path: string): Promise<T> {
      const response = await send(path, { method: "DELETE", headers: authHeaders() });
      if (!response.ok) throw await toError(response);
      return (await response.json()) as T;
    },

    async getBlob(path: string): Promise<Blob> {
      return (await get(path)).blob();
    },

    async getCached<T>(path: string): Promise<T> {
      const cached = etagCache.get(path);
      const headers: Record<string, string> = { ...authHeaders() };
      if (cached) headers["If-None-Match"] = cached.etag;

      const response = await send(path, { method: "GET", headers });
      if (response.status === 304 && cached) return cached.data as T;
      if (!response.ok) throw await toError(response);

      const data = (await response.json()) as T;
      const etag = response.headers.get("ETag");
      if (etag) etagCache.set(path, { etag, data });
      return data;
    },

    async postForm<T>(
      path: string,
      body: FormData,
      headers: Record<string, string> = {},
    ): Promise<HttpResponse<T>> {
      // No se fija Content-Type: el navegador agrega el límite (boundary) del formulario.
      const response = await send(path, {
        method: "POST",
        body,
        headers: { ...authHeaders(), ...headers },
      });
      if (!response.ok) throw await toError(response);
      return {
        data: (await response.json()) as T,
        status: response.status,
        headers: response.headers,
      };
    },
  };
}
