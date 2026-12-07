"""Caché local y acotada de búsquedas; no sustituye la autoridad de MySQL."""

from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, replace
from math import isfinite
from threading import Lock
from time import monotonic

from app.business.matchmaking.elo_queue import Search


@dataclass(frozen=True)
class _Entry:
    search: Search
    expires_at: float


def _copy(search: Search) -> Search:
    # Search es frozen, pero card_ids sigue siendo una lista mutable.
    return replace(search, card_ids=list(search.card_ids))


class MemorySearchCache:
    """TTL fijo y expulsión LRU, compartidos por los hilos de una aplicación.

    Una revisión global cambia al invalidar. Un lector conserva su revisión y
    solo puede publicar si sigue vigente. Así no hacen falta marcas por jugador
    que crezcan sin límite. El bloqueo nunca se mantiene durante consultas SQL.
    """

    def __init__(
        self,
        ttl_seconds: float = 5,
        max_entries: int = 1000,
        *,
        timer: Callable[[], float] = monotonic,
    ) -> None:
        if not isfinite(ttl_seconds) or ttl_seconds <= 0 or max_entries < 1:
            raise ValueError(
                "El TTL debe ser finito y positivo y el límite al menos 1."
            )
        self._ttl = ttl_seconds
        self._max_entries = max_entries
        self._timer = timer
        self._entries: OrderedDict[str, _Entry] = OrderedDict()
        self._revision = 0
        self._lock = Lock()

    def read(self, player_id: str) -> tuple[Search | None, int]:
        """Devuelve una copia vigente y la revisión para un posible llenado."""
        with self._lock:
            entry = self._entries.get(player_id)
            if entry is None:
                return None, self._revision
            if entry.expires_at <= self._timer():
                del self._entries[player_id]
                return None, self._revision
            self._entries.move_to_end(player_id)
            return _copy(entry.search), self._revision

    def store(self, search: Search, revision: int) -> None:
        """Guarda solo si no hubo invalidación desde que comenzó la lectura."""
        with self._lock:
            if revision != self._revision:
                return
            now = self._timer()
            expired = [
                key for key, entry in self._entries.items() if entry.expires_at <= now
            ]
            for key in expired:
                del self._entries[key]
            self._entries[search.player_id] = _Entry(_copy(search), now + self._ttl)
            self._entries.move_to_end(search.player_id)
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)

    def invalidate(self, *player_ids: str) -> None:
        """Elimina jugadores y rechaza llenados iniciados antes de este cambio."""
        with self._lock:
            self._revision += 1
            for player_id in player_ids:
                self._entries.pop(player_id, None)

    def clear(self) -> None:
        """Descarta todas las copias y los llenados anteriores a una expiración."""
        with self._lock:
            self._revision += 1
            self._entries.clear()
