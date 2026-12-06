import { describe, expect, it } from "vitest";

import {
  ApiError,
  NETWORK_ERROR_PREFIX,
  SERVICE_UNAVAILABLE_PREFIX,
  failureMessage,
  withReference,
} from "./errors";

const RETRY = "No se pudo completar la operación. Inténtalo de nuevo.";

describe("mensajes por tipo de error", () => {
  it("explains a network failure and keeps the screen's retry text", () => {
    const error = new ApiError(0, "network_error", "x", null, "sent-1");
    expect(failureMessage(error, RETRY)).toBe(`${NETWORK_ERROR_PREFIX} ${RETRY}`);
  });

  it("says the service is unavailable on 503 and shows the reference", () => {
    const error = new ApiError(503, "service_unavailable", "m", null, "ref-503");
    expect(failureMessage(error, RETRY)).toBe(
      `${SERVICE_UNAVAILABLE_PREFIX} ${RETRY} Referencia: ref-503`,
    );
  });

  it("shows the reference on any 5xx", () => {
    const error = new ApiError(500, "internal_error", "m", null, "ref-500");
    expect(failureMessage(error, RETRY)).toBe(`${RETRY} Referencia: ref-500`);
  });

  it("does not add a reference to 4xx, network errors or 5xx without one", () => {
    expect(
      withReference("m", new ApiError(400, "validation_failed", "m", "x", "r")),
    ).toBe("m");
    expect(withReference("m", new ApiError(0, "network_error", "m", null, "r"))).toBe(
      "m",
    );
    expect(withReference("m", new ApiError(500, "internal_error", "m"))).toBe("m");
    expect(withReference("m", new Error("m"))).toBe("m");
  });

  it("uses the retry text for unknown errors", () => {
    expect(failureMessage(new Error("boom"), RETRY)).toBe(RETRY);
  });
});
