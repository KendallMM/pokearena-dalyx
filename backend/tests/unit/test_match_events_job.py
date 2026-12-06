"""Presupuesto de ejecución del historial sin bloquear otros trabajos."""

from unittest.mock import Mock

from pymongo.errors import AutoReconnect

from app.business.automatic_tasks.match_events_job import (
    MatchEventsJob,
    PendingMatchEvent,
)
from app.business.shared.errors import ServiceUnavailableError


def test_document_outage_leaves_event_pending_and_yields_shared_thread(monkeypatch):
    pending, history = Mock(), Mock()
    event = pending.next_pending.return_value
    history.store.side_effect = ServiceUnavailableError("MongoDB no disponible.")
    ticks = iter((0.0, 0.0, 1.0, 5.0))
    monkeypatch.setattr(
        "app.business.automatic_tasks.match_events_job.monotonic",
        lambda: next(ticks),
    )

    MatchEventsJob(pending, history, 5).run()

    pending.next_pending.assert_called_once_with(None)
    history.store.assert_called_once_with(event, 4)
    pending.mark_copied.assert_not_called()


def test_pending_event_warning_names_the_event_and_the_cause(monkeypatch, logs):
    pending, history = Mock(), Mock()
    event = PendingMatchEvent("ev-1", "m-1", {"type": "match_started"}, None)
    pending.next_pending.side_effect = [event, None]
    failure = ServiceUnavailableError("No se pudo guardar el evento de partida.")
    failure.__cause__ = AutoReconnect("mongodb://usuario:clave@mongo caído")
    history.store.side_effect = failure
    monkeypatch.setattr(
        "app.business.automatic_tasks.match_events_job.monotonic", lambda: 0.0
    )

    MatchEventsJob(pending, history, 5).run()

    warning = logs.one("match_event_pending")
    assert warning["level"] == "WARNING"
    assert warning["context"]["event_id"] == "ev-1"
    assert warning["context"]["match_id"] == "m-1"
    assert warning["context"]["cause_type"] == "AutoReconnect"
    logs.assert_hidden("clave@")
