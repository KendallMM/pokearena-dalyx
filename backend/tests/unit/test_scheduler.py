"""Planificador y trabajo de miniaturas."""

import logging
import re
import threading

from app.business.automatic_tasks.scheduler import Scheduler, job_correlation_id
from app.business.automatic_tasks.thumbnail_job import ThumbnailJob
from app.business.catalog.content.cards.models import CreateCard
from app.observability.logging import correlation_id_var
from tests.unit.image_helpers import make_image


class CountingJob:
    name = "counting"

    def __init__(self) -> None:
        self.runs = 0
        self.ran_twice = threading.Event()

    def run(self) -> None:
        self.runs += 1
        if self.runs >= 2:
            self.ran_twice.set()


class FailingJob:
    name = "failing"

    def run(self) -> None:
        raise RuntimeError("falla")


def test_run_once_runs_every_job() -> None:
    first, second = CountingJob(), CountingJob()
    Scheduler([first, second], 1).run_once()
    assert (first.runs, second.runs) == (1, 1)


def test_a_failing_job_does_not_stop_the_others() -> None:
    working = CountingJob()
    Scheduler([FailingJob(), working], 1).run_once()
    assert working.runs == 1


def test_scheduler_repeats_in_background_and_stops() -> None:
    job = CountingJob()
    scheduler = Scheduler([job], interval_seconds=0.01)
    scheduler.start()
    assert job.ran_twice.wait(timeout=5)
    scheduler.stop()
    runs_after_stop = job.runs
    threading.Event().wait(0.1)
    assert job.runs == runs_after_stop


def test_starting_twice_does_not_create_a_second_thread() -> None:
    scheduler = Scheduler([CountingJob()], interval_seconds=0.01)
    scheduler.start()
    first_thread = scheduler._thread
    scheduler.start()
    assert scheduler._thread is first_thread
    scheduler.stop()


def test_thumbnail_job_asks_cards_to_process_pending(
    card_service, card_repository
) -> None:
    card_service.create_card(
        CreateCard("Charmander", 3, 5, "FUE", "COMMON", "HAB-000", make_image(600, 840))
    )
    ThumbnailJob(card_service).run()
    assert card_repository.rows[1]["status"].value == "available"


def test_scheduler_runs_jobs_with_independent_intervals(monkeypatch):
    now = 0.0
    events = []

    class TimedJob:
        def __init__(self, name):
            self.name = name

        def run(self):
            events.append((self.name, now))

    scheduler = Scheduler(
        [TimedJob("match"), TimedJob("expire")],
        2,
        job_intervals={"expire": 3},
    )

    def advance(seconds):
        nonlocal now
        now += seconds
        if now > 6:
            scheduler._stop.set()

    monkeypatch.setattr("app.business.automatic_tasks.scheduler.monotonic", lambda: now)
    monkeypatch.setattr(scheduler._stop, "wait", advance)
    scheduler._loop()
    assert events == [
        ("match", 0),
        ("expire", 0),
        ("match", 2),
        ("expire", 3),
        ("match", 4),
        ("match", 6),
        ("expire", 6),
    ]


# --- Correlación y logs por pasada -------------------------------

JOB_ID = re.compile(r"^job-(?P<name>[a-z_]+)-[0-9a-f]{8}$")


class RecordingJob:
    def __init__(self, name: str) -> None:
        self.name = name
        self.seen: list[str | None] = []

    def run(self) -> None:
        self.seen.append(correlation_id_var.get())


def test_job_correlation_id_format() -> None:
    match = JOB_ID.fullmatch(job_correlation_id("thumbnails"))
    assert match and match["name"] == "thumbnails"


def test_each_job_run_has_its_own_correlation_id_and_it_is_reset() -> None:
    first, second = RecordingJob("match"), RecordingJob("expire")
    scheduler = Scheduler([first, second], 1)
    token = correlation_id_var.set("fuera-del-job")
    try:
        scheduler.run_once()
        scheduler.run_once()
        assert correlation_id_var.get() == "fuera-del-job"
    finally:
        correlation_id_var.reset(token)
    ids = first.seen + second.seen
    assert len(set(ids)) == 4  # una por job y por pasada
    assert all(JOB_ID.fullmatch(cid) for cid in first.seen + second.seen)
    assert all(cid.startswith("job-match-") for cid in first.seen)
    assert all(cid.startswith("job-expire-") for cid in second.seen)
    assert correlation_id_var.get() is None


def test_job_run_logs_its_duration_in_debug(caplog) -> None:
    caplog.set_level(logging.DEBUG, logger="app.business.automatic_tasks.scheduler")
    Scheduler([RecordingJob("match")], 1).run_once()
    (record,) = [
        r
        for r in caplog.records
        if getattr(r, "context", {}).get("event") == "job_run_completed"
    ]
    assert record.levelno == logging.DEBUG
    assert record.context["job"] == "match"
    assert record.context["duration_ms"] >= 0


class _CorrelationAtEmit(logging.Handler):
    """Guarda el correlation_id vigente cuando se emite cada registro."""

    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.seen: list[tuple[int, str | None]] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.seen.append((record.levelno, correlation_id_var.get()))


def test_failing_job_logs_the_exception_with_its_correlation_id(caplog) -> None:
    caplog.set_level(logging.DEBUG, logger="app.business.automatic_tasks.scheduler")
    capture = _CorrelationAtEmit()
    job_logger = logging.getLogger("app.business.automatic_tasks.scheduler")
    job_logger.addHandler(capture)
    try:
        Scheduler([FailingJob()], 1).run_once()
    finally:
        job_logger.removeHandler(capture)
    (record,) = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert record.exc_info and record.exc_info[0] is RuntimeError
    assert record.context == {"event": "job_failed", "job": "failing"}
    error_ids = [cid for level, cid in capture.seen if level == logging.ERROR]
    debug_ids = [cid for level, cid in capture.seen if level == logging.DEBUG]
    assert error_ids[0].startswith("job-failing-")
    assert debug_ids == error_ids  # la misma pasada
    assert correlation_id_var.get() is None
