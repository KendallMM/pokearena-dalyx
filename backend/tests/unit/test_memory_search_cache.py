"""Vencimiento, aislamiento y carreras de llenado del caché de búsqueda."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
from threading import Event

import pytest
from pydantic import ValidationError

from app.business.matchmaking.elo_queue import Search
from app.persistence.cache.memory_searches import MemorySearchCache


class Timer:
    def __init__(self):
        self.instant = 0.0

    def __call__(self):
        return self.instant


def entry(player="a"):
    return Search(
        id=f"search-{player}",
        player_id=player,
        deck_id="deck",
        card_ids=list(range(12)),
        elo=0,
        mode="ranked",
        status="waiting",
        created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )


def put(cache, search):
    _, revision = cache.read(search.player_id)
    cache.store(search, revision)


def test_fixed_ttl_expires_at_boundary_and_hits_do_not_extend_it():
    timer = Timer()
    cache = MemorySearchCache(ttl_seconds=5, timer=timer)
    put(cache, entry())
    timer.instant = 3
    assert cache.read("a")[0] == entry()
    timer.instant = 5
    assert cache.read("a")[0] is None


def test_entries_are_isolated_by_player_and_mutable_lists_are_copied():
    cache = MemorySearchCache()
    original = entry()
    put(cache, original)
    put(cache, entry("b"))
    original.card_ids.clear()
    copy = cache.read("a")[0]
    assert copy.card_ids == list(range(12))
    copy.card_ids.clear()
    assert cache.read("a")[0].card_ids == list(range(12))
    cache.invalidate("a")
    assert cache.read("a")[0] is None
    assert cache.read("b")[0].player_id == "b"


def test_capacity_evicts_least_recently_read_entry():
    cache = MemorySearchCache(max_entries=2)
    put(cache, entry("a"))
    put(cache, entry("b"))
    assert cache.read("a")[0] is not None
    put(cache, entry("c"))
    assert cache.read("a")[0] is not None
    assert cache.read("b")[0] is None
    assert cache.read("c")[0] is not None


def test_store_removes_expired_entries_before_evicting_live_ones():
    timer = Timer()
    cache = MemorySearchCache(max_entries=2, timer=timer)
    put(cache, entry("a"))
    timer.instant = 2
    put(cache, entry("b"))
    cache.read("a")  # La vencida será más reciente en LRU que la que sigue viva.
    timer.instant = 5
    put(cache, entry("c"))
    assert cache.read("a")[0] is None
    assert cache.read("b")[0] is not None
    assert cache.read("c")[0] is not None


@pytest.mark.parametrize("clear", [False, True])
def test_invalidation_rejects_an_in_flight_fill_even_if_entry_was_absent(clear):
    cache = MemorySearchCache()
    reading, resume = Event(), Event()

    def old_reader():
        _, revision = cache.read("a")
        reading.set()
        assert resume.wait(5)
        cache.store(entry(), revision)

    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(old_reader)
        try:
            assert reading.wait(5)
            if clear:
                cache.clear()
            else:
                cache.invalidate("a")
            current = replace(entry(), status="cancelled")
            put(cache, current)
        finally:
            resume.set()
        pending.result(timeout=5)
    assert cache.read("a")[0] == current


def test_concurrent_access_remains_bounded_and_returns_the_correct_owner():
    cache = MemorySearchCache(max_entries=8)

    def use_cache(index):
        player = str(index % 16)
        put(cache, entry(player))
        result, _ = cache.read(player)
        assert result is None or result.player_id == player
        cache.invalidate(player)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(use_cache, range(200)))
    # Después de la actividad concurrente se conserva la política de capacidad.
    for index in range(9):
        put(cache, entry(str(index)))
    assert cache.read("0")[0] is None
    assert all(cache.read(str(index))[0] is not None for index in range(1, 9))


@pytest.mark.parametrize(
    "options",
    [
        {"ttl_seconds": 0},
        {"ttl_seconds": -1},
        {"ttl_seconds": float("inf")},
        {"ttl_seconds": float("nan")},
        {"max_entries": 0},
    ],
)
def test_invalid_cache_configuration_is_rejected(options):
    with pytest.raises(ValueError):
        MemorySearchCache(**options)


@pytest.mark.parametrize(
    "field,value",
    [
        ("search_cache_ttl_seconds", 0),
        ("search_cache_ttl_seconds", float("inf")),
        ("search_cache_ttl_seconds", float("nan")),
        ("search_cache_max_entries", 0),
    ],
)
def test_settings_validate_cache_limits(settings, field, value):
    with pytest.raises(ValidationError):
        type(settings)(**{**settings.model_dump(), field: value})
