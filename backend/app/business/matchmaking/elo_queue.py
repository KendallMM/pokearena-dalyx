"""Fila clasificatoria y coordinación del emparejamiento."""

import logging
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from hashlib import sha256
from typing import Protocol
from uuid import uuid4

from app.business.collection.decks import DeckService
from app.business.game.match_start import MatchPreparationError
from app.business.game.matches import MatchService
from app.business.matchmaking.bot import Bot
from app.business.shared.errors import (
    BotMatchUnavailableError,
    ConflictError,
    NotFoundError,
    ServiceUnavailableError,
    ValidationFailedError,
)
from app.business.shared.ports import Clock, Transaction, TransactionManager
from app.observability.logging import error_context

logger = logging.getLogger(__name__)
MIN_CUBES = 8
BOT_OFFER_SECONDS = 60
INITIAL_RANGE = 100
RANGE_INCREMENT = 50
RANGE_INTERVAL = 10
MAX_RANGE = 400
MATCH_FAILURE = "No se pudo crear la partida. La búsqueda sigue en espera."
# Fallos previstos al crear una partida: se registran en WARNING sin traceback.
# Cualquier otro es inesperado y se registra con logger.exception.
EXPECTED_MATCH_ERRORS = (ConflictError, ServiceUnavailableError)


@dataclass(frozen=True)
class Search:
    id: str
    player_id: str
    deck_id: str
    card_ids: list[int]
    elo: int
    mode: str
    status: str
    created_at: datetime
    match_id: str | None = None
    error: str | None = None
    last_seen_at: datetime | None = None


class SearchCache(Protocol):
    """Copias locales; la revisión impide rellenar después de una invalidación."""

    # El negocio define qué necesita del caché sin importar su implementación.
    # read entrega el dato y una revisión: store usa esa revisión para rechazar
    # una copia que se leyó antes de que otra solicitud invalidara el caché.
    def read(self, player_id: str) -> tuple[Search | None, int]: ...
    def store(self, search: Search, revision: int) -> None: ...
    def invalidate(self, *player_ids: str) -> None: ...
    def clear(self) -> None: ...


class SearchRepository(Protocol):
    def operation(
        self, tx: Transaction, player_id: str, key_hash: str
    ) -> Search | None: ...
    def record_operation(
        self, tx: Transaction, search: Search, key_hash: str
    ) -> None: ...
    def add(self, tx: Transaction, search: Search) -> Search: ...
    def consult(
        self, tx: Transaction, player_id: str, now: datetime, cutoff: datetime
    ) -> Search | None: ...
    def touch(
        self,
        tx: Transaction,
        player_id: str,
        search_id: str,
        now: datetime,
        cutoff: datetime,
    ) -> bool: ...
    def in_transaction(
        self, tx: Transaction, player_id: str, search_id: str
    ) -> Search | None: ...
    def expire(self, tx: Transaction, cutoff: datetime) -> int: ...
    def cancel_waiting(
        self, tx: Transaction, player_id: str, search_id: str
    ) -> Search | None: ...
    def reserve_bot(self, tx: Transaction, search_id: str, cutoff: datetime) -> int: ...
    def found_bot(self, tx: Transaction, search_id: str, match_id: str) -> int: ...
    def count_abandoned(
        self, tx: Transaction, ids: tuple[str, str], cutoff: datetime
    ) -> int: ...
    def get(self, player_id: str, search_id: str) -> Search | None: ...
    def waiting(self, cutoff: datetime | None = None) -> list[Search]: ...
    def reserve(self, tx: Transaction, ids: tuple[str, str]) -> int: ...
    def found(self, tx: Transaction, ids: tuple[str, str], match_id: str) -> int: ...
    def record_failure(self, ids: tuple[str, str], message: str) -> None: ...


class QueuePlayers(Protocol):
    def lock_players(self, tx: Transaction, player_ids: list[str]) -> None: ...
    def elo(self, tx: Transaction, player_id: str) -> int: ...


class CubeBalances(Protocol):
    def balance(self, tx: Transaction, player_id: str) -> int: ...


def elo_range(seconds: float) -> int:
    return min(
        MAX_RANGE,
        INITIAL_RANGE + RANGE_INCREMENT * int(max(0, seconds) // RANGE_INTERVAL),
    )


def compatible_pairs(
    waiting: list[Search], now: datetime
) -> list[tuple[Search, Search]]:
    """Prioriza las búsquedas antiguas y respeta el rango de Elo de ambos jugadores."""
    ordered = sorted(waiting, key=lambda search: (search.created_at, search.id))
    ranges = {
        search.id: elo_range((now - search.created_at).total_seconds())
        for search in ordered
    }
    paired: set[str] = set()
    pairs = []
    for index, search in enumerate(ordered):
        if search.player_id in paired:
            continue
        candidates = (
            rival
            for rival in ordered[index + 1 :]
            if rival.player_id != search.player_id
            and rival.player_id not in paired
            and abs(search.elo - rival.elo) <= min(ranges[search.id], ranges[rival.id])
        )
        rival = min(
            candidates, key=lambda other: abs(search.elo - other.elo), default=None
        )
        if rival is not None:
            pairs.append((search, rival))
            paired.update((search.player_id, rival.player_id))
    return pairs


class EloQueue:
    """Gestiona el ingreso a la fila y coordina la creación de partidas."""

    def __init__(
        self,
        searches: SearchRepository,
        decks: DeckService,
        matches: MatchService,
        players: QueuePlayers,
        cubes: CubeBalances,
        transactions: TransactionManager,
        clock: Clock,
        *,
        bot: Bot | None = None,
        inactivity_seconds: int = 15,
        cache: SearchCache | None = None,
    ) -> None:
        self.searches = searches
        self.decks = decks
        self.matches = matches
        self.players = players
        self.cubes = cubes
        self.transactions = transactions
        self.clock = clock
        self.bot = bot
        self.inactivity = timedelta(seconds=inactivity_seconds)
        # Sin caché se conserva el flujo completo por SQL. La optimización es
        # opcional y no reemplaza las validaciones ni las transacciones del juego.
        self.cache = cache

    def _invalidate(self, *player_ids: str) -> None:
        if self.cache is not None:
            self.cache.invalidate(*player_ids)

    def enter(
        self,
        player_id: str,
        deck_id: str | None,
        *,
        mode: str = "ranked",
        key_hash: str | None = None,
    ) -> tuple[Search, bool]:
        """Valida el ingreso y devuelve la búsqueda nueva o vigente."""
        deck_id = deck_id.strip() if deck_id else ""
        with self.transactions.begin() as tx:
            # El bloqueo serializa el ingreso con la creación de partidas.
            # MySQL conserva la operación incluso si se pierde la respuesta en Redis.
            self.players.lock_players(tx, [player_id])
            if key_hash is not None:
                previous = self.searches.operation(tx, player_id, key_hash)
                if previous is not None:
                    if previous.mode != mode or previous.deck_id != deck_id:
                        raise ConflictError(
                            "La clave de operación ya pertenece a otra solicitud.",
                            "Idempotency-Key",
                        )
                    return previous, False
            cards = []
            deck_error = None
            if deck_id:
                try:
                    cards = self.decks.validate_for_play(tx, player_id, deck_id)
                except (NotFoundError, ValidationFailedError) as error:
                    deck_error = error
            match_id = self.matches.active(player_id, tx)
            balance = self.cubes.balance(tx, player_id)
            elo = self.players.elo(tx, player_id)
            # Los errores del deck tienen prioridad sobre la partida activa y el saldo.
            if not deck_id:
                raise ValidationFailedError(
                    "Selecciona un deck para buscar partida.", "deck_id"
                )
            if deck_error is not None:
                raise deck_error
            if match_id:
                raise ConflictError(f"Ya estás en la partida activa {match_id}.")
            if mode == "ranked" and balance < MIN_CUBES:
                raise ValidationFailedError(
                    f"Tienes {balance} cubos. Necesitas al menos {MIN_CUBES} para buscar partida clasificatoria. Compra cubos para continuar.",
                    "cubes",
                )
            started_at = self.clock.now()
            proposed = Search(
                str(uuid4()),
                player_id,
                deck_id,
                cards,
                elo,
                mode,
                "waiting",
                started_at,
                last_seen_at=started_at,
            )
            search = self.searches.add(tx, proposed)
            if search.mode != mode or search.deck_id != deck_id:
                name = "clasificatoria" if search.mode == "ranked" else "de torneo"
                logger.info(
                    "Conflicto con la búsqueda %s",
                    search.id,
                    extra={
                        "context": {
                            "event": "search_conflict",
                            "user_id": player_id,
                            "search_id": search.id,
                        }
                    },
                )
                raise ConflictError(
                    f"La búsqueda vigente {search.id} es {name} y usa el deck {search.deck_id}. Sal de esa búsqueda antes de continuar.",
                    "deck_id",
                )
            if key_hash is not None:
                self.searches.record_operation(tx, search, key_hash)
        # El bloque anterior ya confirmó la transacción. Invalidar aquí evita
        # conservar la búsqueda anterior al crear una nueva para este jugador.
        self._invalidate(player_id)
        created = search.id == proposed.id
        logger.info(
            "Búsqueda %s %s",
            search.id,
            "creada" if created else "reutilizada",
            extra={
                "context": {
                    "event": "search_created" if created else "search_reused",
                    "user_id": player_id,
                    "search_id": search.id,
                    "deck_id": search.deck_id,
                    "mode": search.mode,
                    "elo": search.elo,
                }
            },
        )
        return search, created

    def consult(self, player_id: str) -> tuple[Search, int, bool]:
        """Registra actividad vigente y devuelve la búsqueda, la espera y la oferta."""
        populate = False
        revision = 0
        with self.transactions.begin() as tx:
            # Conservamos la serialización con cancelar y asignar partida:
            # el caché ahorra el SELECT del estado, no este bloqueo de MySQL.
            self.players.lock_players(tx, [player_id])
            now = self.clock.now()
            # Cache-aside: intentamos reutilizar una copia por jugador; si falta
            # o venció, la implementación devuelve None y consultamos MySQL.
            cached, revision = (
                self.cache.read(player_id) if self.cache is not None else (None, 0)
            )
            search = None
            if cached is not None:
                # Incluso un acierto registra actividad en SQL. Si omitiéramos
                # este UPDATE, el planificador podría expirar a un jugador que
                # sigue consultando. El WHERE impide revivir búsquedas inactivas.
                active = self.searches.touch(
                    tx, player_id, cached.id, now, now - self.inactivity
                )
                if active and cached.status == "waiting":
                    # Actualizamos la copia devuelta, sin renovar el TTL del caché.
                    search = replace(cached, last_seen_at=now)
                elif cached.status in {"found", "cancelled", "expired"}:
                    # Los estados cerrados no necesitan renovar actividad.
                    # Una nueva búsqueda del mismo jugador invalida esta entrada.
                    search = cached
            if search is None:
                # También volvemos a SQL si la copia decía waiting pero touch
                # detectó que ya no espera o superó el límite de inactividad.
                search = self._require(
                    self.searches.consult(tx, player_id, now, now - self.inactivity)
                )
                populate = True
            logger.debug(
                "Consulta de búsqueda desde %s", "MySQL" if populate else "memoria"
            )
        # Publicamos después del commit para no guardar datos de un rollback.
        # Si otra operación invalidó mientras leíamos SQL, cambió la revisión y
        # store rechaza este llenado. Los aciertos no renuevan el TTL.
        if populate and self.cache is not None:
            self.cache.store(search, revision)
        # Estos valores dependen del tiempo actual: calculamos ambos en cada
        # respuesta para que el contador y la oferta del bot sigan avanzando.
        wait = max(0, int((now - search.created_at).total_seconds()))
        return search, wait, self._offers_bot(search, now)

    def _offers_bot(self, search: Search, now: datetime) -> bool:
        return (
            search.mode == "ranked"
            and search.status == "waiting"
            and (search.last_seen_at or search.created_at) >= now - self.inactivity
            and (now - search.created_at).total_seconds() >= BOT_OFFER_SECONDS
        )

    def leave(self, player_id: str, search_id: str) -> Search:
        search, _ = self.leave_with_outcome(player_id, search_id)
        return search

    def leave_with_outcome(self, player_id: str, search_id: str) -> tuple[Search, bool]:
        """Devuelve la búsqueda y si ya estaba terminada al solicitar la salida."""
        with self.transactions.begin() as tx:
            self.players.lock_players(tx, [player_id])
            cancelled = self.searches.cancel_waiting(tx, player_id, search_id)
            if cancelled is not None:
                result = cancelled, False
                search, already_ended = cancelled, False
            else:
                search = self._require(
                    self.searches.in_transaction(tx, player_id, search_id)
                )
                if search.status == "found":
                    raise ConflictError(
                        f"La búsqueda ya encontró la partida {search.match_id}.",
                        "match_id",
                    )
                result = search, True
        # La cancelación ya está confirmada: la próxima consulta reconstruye
        # el estado desde SQL en lugar de devolver el waiting que había en memoria.
        self._invalidate(player_id)
        return result
                already_ended = True
        logger.info(
            "Salida de la búsqueda %s",
            search.id,
            extra={
                "context": {
                    "event": "search_cancelled",
                    "user_id": player_id,
                    "search_id": search.id,
                    "already_ended": already_ended,
                    "status": search.status,
                }
            },
        )
        return search, already_ended

    def expire_abandoned(self) -> int:
        """Marca como expiradas las búsquedas que superaron el límite de inactividad."""
        with self.transactions.begin() as tx:
            expired = self.searches.expire(tx, self.clock.now() - self.inactivity)
        if expired and self.cache is not None:
            # La operación es masiva. Vaciar evita consultar IDs solo para invalidar.
            # Perder copias vigentes solo causa nuevas lecturas; no pierde búsquedas.
            self.cache.clear()
        if expired:
            logger.info(
                "%d búsquedas expiradas por inactividad",
                expired,
                extra={"context": {"event": "searches_expired", "count": expired}},
            )
        return expired

    def accept_bot(self, player_id: str, search_id: str, key_hash: str) -> str:
        """Reserva la búsqueda y confirma la partida y su clave en la misma transacción."""
        # Separa las claves de ingreso a la fila y las de aceptación del bot.
        operation_key = sha256(f"bot:{search_id}:{key_hash}".encode()).hexdigest()
        context = {"user_id": player_id, "search_id": search_id}
        try:
            with self.transactions.begin() as tx:
                # Aceptar el bot es una decisión de negocio: siempre se verifica
                # contra SQL, aunque la interfaz mostrara una oferta desde el caché.
                self.players.lock_players(tx, [player_id])
                previous = self.searches.operation(tx, player_id, operation_key)
                if previous is not None and previous.match_id:
                    return previous.match_id
                search = self._require(
                    self.searches.in_transaction(tx, player_id, search_id)
                )
                now = self.clock.now()
                if not self._offers_bot(search, now):
                    raise self._bot_conflict(search)
                if self.searches.reserve_bot(tx, search.id, now - self.inactivity) != 1:
                    # El diagnóstico distingue una partida asignada de otros
                    # motivos por los que la búsqueda ya no admite la oferta.
                    current = self._require(
                        self.searches.in_transaction(tx, player_id, search_id)
                    )
                    raise self._bot_conflict(current)
                if self.bot is None:
                    raise ServiceUnavailableError(
                        "La oferta del bot no está disponible."
                    )
                opponent = self.bot.prepare(tx)
                try:
                    match_id = self.matches.create_against_bot(tx, search, opponent)
                except MatchPreparationError as exc:
                    raise BotMatchUnavailableError(exc.message) from exc
                except ConflictError as exc:
                    raise ServiceUnavailableError(MATCH_FAILURE) from exc
                if self.searches.found_bot(tx, search.id, match_id) != 1:
                    raise ServiceUnavailableError(MATCH_FAILURE)
                self.searches.record_operation(tx, search, operation_key)
        except (NotFoundError, ConflictError):
            raise
        except Exception as exc:
            # Si el commit llegó a MySQL antes de perder la conexión, la clave
            # duradera y la asociación de partida ya existen juntas.
            try:
                with self.transactions.begin() as tx:
                    self.players.lock_players(tx, [player_id])
                    previous = self.searches.operation(tx, player_id, operation_key)
                    if previous is not None and previous.match_id:
                        self._log_bot_match(previous.match_id, context, recovered=True)
                        return previous.match_id
            except ServiceUnavailableError as recovery_error:
                logger.warning(
                    "No se pudo comprobar la partida contra el bot",
                    extra={
                        "context": {
                            "event": "bot_match_recovery_unavailable",
                            **context,
                            **error_context(recovery_error),
                        }
                    },
                )
            self._log_match_failure(
                "Falló la partida contra el bot",
                exc,
                {"event": "bot_match_failed", **context},
            )
            if isinstance(exc, BotMatchUnavailableError):
                raise
            raise BotMatchUnavailableError(
                "No se pudo iniciar la partida contra el bot. Consulta tu búsqueda y reintenta."
            ) from exc
        finally:
            # También cubre la recuperación de un COMMIT cuya respuesta se perdió.
            # finally se ejecuta después de cerrar los bloques transaccionales;
            # invalidar tras un rollback también es seguro: solo descarta una copia.
            self._invalidate(player_id)
        self._log_bot_match(match_id, context, recovered=False)
        return match_id

    @staticmethod
    def _log_bot_match(match_id: str, context: dict, *, recovered: bool) -> None:
        """Partida contra el bot creada. ``recovered`` indica si ya existía y se
        recuperó al repetir la operación."""
        logger.info(
            "Partida %s contra el bot creada",
            match_id,
            extra={
                "context": {
                    "event": "bot_match_created",
                    "match_id": match_id,
                    "recovered": recovered,
                    **context,
                }
            },
        )

    @staticmethod
    def _log_match_failure(message: str, error: Exception, context: dict) -> None:
        """Fallo previsto: WARNING con tipo y causa. Inesperado: traceback completo."""
        if isinstance(error, EXPECTED_MATCH_ERRORS):
            logger.warning(
                message, extra={"context": {**context, **error_context(error)}}
            )
        else:
            logger.exception(message, extra={"context": context})

    @staticmethod
    def _bot_conflict(search: Search) -> ConflictError:
        if search.match_id:
            return ConflictError(
                f"La búsqueda ya encontró la partida {search.match_id}.", "match_id"
            )
        if search.status in ("cancelled", "expired"):
            status = "cancelada" if search.status == "cancelled" else "expirada"
            return ConflictError(f"La búsqueda está {status}.", "search_id")
        return ConflictError(
            "La oferta de jugar contra el bot no está disponible.", "search_id"
        )

    def get(self, player_id: str, search_id: str) -> Search:
        # Los reintentos por identificador consultan el dato vigente de SQL.
        # El caché local se aplica solo a la consulta periódica de búsqueda actual.
        return self._require(self.searches.get(player_id, search_id))

    @staticmethod
    def _require(search: Search | None) -> Search:
        if search is None:
            raise NotFoundError("La búsqueda no existe.", "search_id")
        return search

    def match_waiting(self) -> None:
        """Lee la fila y procesa las parejas compatibles que encuentre."""
        now = self.clock.now()
        # La selección de rivales también lee SQL: una copia de la interfaz
        # nunca decide qué jugadores se reservan ni qué partida se crea.
        pairs = compatible_pairs(self.searches.waiting(now - self.inactivity), now)
        # La duración de la pasada la registra el planificador.
        logger.debug(
            "Emparejamiento clasificatorio: %d parejas candidatas",
            len(pairs),
            extra={"context": {"event": "matchmaking_pass", "pairs": len(pairs)}},
        )
        for first, second in pairs:
            self.match_pair(first, second)

    def match_pair(self, first: Search, second: Search) -> None:
        """Reserva la pareja y registra su partida en la misma transacción."""
        ids = (first.id, second.id)
        context = {"search_ids": list(ids)}
        try:
            with self.transactions.begin() as tx:
                # Bloquea a los jugadores antes de reservar para serializar el
                # emparejamiento con el ingreso a la fila y la cancelación.
                self.players.lock_players(
                    tx, sorted((first.player_id, second.player_id))
                )
                cutoff = self.clock.now() - self.inactivity
                if (
                    self.searches.count_abandoned(tx, ids, cutoff)
                    or self.searches.reserve(tx, ids) != 2
                ):
                    tx.rollback()
                    logger.info(
                        "Pareja descartada por concurrencia: %s, %s",
                        *ids,
                        extra={"context": {"event": "match_pair_discarded", **context}},
                    )
                    return
                # El gestor confirma al salir del bloque si se actualizaron las dos filas.
                match_id = self.matches.create(tx, first, second)
                if self.searches.found(tx, ids, match_id) != 2:
                    raise RuntimeError("La pareja no actualizó las dos búsquedas")
        except Exception as error:
            # Guarda el diagnóstico en una transacción aparte para que sobreviva
            # al rollback de la reserva y la creación de la partida.
            self._log_match_failure(
                f"Transacción interrumpida para {ids[0]} y {ids[1]}",
                error,
                {"event": "match_pair_failed", **context},
            )
            try:
                # Una desconexión durante COMMIT puede dejar la partida confirmada.
                confirmed = self.searches.get(first.player_id, first.id)
                rival = self.searches.get(second.player_id, second.id)
                if (
                    confirmed
                    and rival
                    and confirmed.match_id
                    and confirmed.match_id == rival.match_id
                ):
                    self._log_match_created(confirmed.match_id, context, recovered=True)
                    return
                message = (
                    error.message if isinstance(error, ConflictError) else MATCH_FAILURE
                )
                self.searches.record_failure(ids, message)
            except Exception as recovery_error:
                # La pareja sigue en espera y se reintenta en la siguiente pasada.
                self._log_match_failure(
                    "No se pudo comprobar el emparejamiento",
                    recovery_error,
                    {"event": "match_pair_recovery_failed", **context},
                )
            return
        finally:
            # Se ejecuta al cerrar las transacciones, incluso la del diagnóstico.
            # Ambos jugadores pueden tener una copia waiting. Invalidamos a los
            # dos para mostrar la partida asignada o el nuevo mensaje de error.
            self._invalidate(first.player_id, second.player_id)
        logger.info("Partida %s confirmada para %s y %s", match_id, *ids)
        self._log_match_created(match_id, context, recovered=False)

    @staticmethod
    def _log_match_created(match_id: str, context: dict, *, recovered: bool) -> None:
        """Pareja emparejada. ``recovered`` indica que la partida se confirmó al
        revisar un fallo anterior y no en esta pasada."""
        logger.info(
            "Partida %s confirmada para %s",
            match_id,
            ", ".join(context["search_ids"]),
            extra={
                "context": {
                    "event": "match_created",
                    "match_id": match_id,
                    "mode": "ranked",
                    "recovered": recovered,
                    **context,
                }
            },
        )
