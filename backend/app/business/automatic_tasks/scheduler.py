"""Planificador: ejecuta los trabajos en segundo plano cada cierto tiempo."""

import logging
import threading
import uuid
from collections.abc import Mapping
from time import monotonic, perf_counter
from typing import Protocol

from app.observability.logging import correlation_id_var

logger = logging.getLogger(__name__)
# Caracteres del uuid que identifican una pasada en su correlation_id.
RUN_ID_LENGTH = 8


def job_correlation_id(job_name: str) -> str:
    """Identificador de una pasada: job-<nombre>-<uuid corto>."""
    return f"job-{job_name}-{uuid.uuid4().hex[:RUN_ID_LENGTH]}"


class Job(Protocol):
    """Trabajo en segundo plano."""

    name: str

    def run(self) -> None:
        """Ejecuta una pasada del trabajo."""
        ...


class Scheduler:
    """Corre los trabajos en un hilo propio, fuera del manejo de solicitudes.

    Un error en un trabajo se registra y no detiene al planificador ni a los demás.
    Cada pasada tiene su propio correlation_id, que se restablece al terminar.
    Si hay varias instancias de la API, cada una tiene su planificador; cada trabajo
    debe evitar que dos instancias procesen lo mismo (ver ADR de tareas automáticas).
    """

    def __init__(
        self,
        jobs: list[Job],
        interval_seconds: float,
        *,
        job_intervals: Mapping[str, float] | None = None,
    ) -> None:
        self._jobs = jobs
        self._interval_seconds = interval_seconds
        self._job_intervals = dict(job_intervals or {})
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def run_once(self) -> None:
        """Ejecuta cada trabajo una vez."""
        for job in self._jobs:
            self._run_job(job)

    @staticmethod
    def _run_job(job: Job) -> None:
        token = correlation_id_var.set(job_correlation_id(job.name))
        started = perf_counter()
        try:
            job.run()
        except Exception:
            # Borde del job: aquí se registra la excepción, una sola vez.
            logger.exception(
                "Falló el trabajo %s",
                job.name,
                extra={"context": {"event": "job_failed", "job": job.name}},
            )
        finally:
            logger.debug(
                "Pasada del trabajo %s terminada",
                job.name,
                extra={
                    "context": {
                        "event": "job_run_completed",
                        "job": job.name,
                        "duration_ms": round((perf_counter() - started) * 1000, 1),
                    }
                },
            )
            correlation_id_var.reset(token)

    def start(self) -> None:
        """Arranca el hilo. Llamarlo dos veces no crea un segundo hilo."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name="scheduler", daemon=True
        )
        self._thread.start()

    def stop(self, timeout: float = 10) -> None:
        """Pide que termine y espera a que acabe la pasada en curso."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)

    def _loop(self) -> None:
        if not self._job_intervals:
            while not self._stop.is_set():
                self.run_once()
                self._stop.wait(self._interval_seconds)
            return

        deadlines = [monotonic()] * len(self._jobs)
        while not self._stop.is_set():
            for index, job in enumerate(self._jobs):
                now = monotonic()
                if now >= deadlines[index]:
                    interval = self._job_intervals.get(job.name, self._interval_seconds)
                    deadlines[index] = now + interval
                    self._run_job(job)
            next_run = min(deadlines, default=monotonic() + self._interval_seconds)
            self._stop.wait(max(0, next_run - monotonic()))
