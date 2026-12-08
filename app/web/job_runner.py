"""Bounded background job runner for slow, request-blocking work
(EPUB compiles, LLM blueprint generation) so it can't starve the rest
of the app the way it did during the incident that motivated this module.

Kept deliberately small: no new infra (Celery/Redis) is warranted for a
single-VM deployment, so this is just a dedicated, size-capped thread pool
separate from Starlette's own request-handling threadpool.
"""
import logging
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from typing import Callable, Optional

from app.database.session import db_session

logger = logging.getLogger(__name__)

JOB_WORKERS = int(os.environ.get("JOB_WORKERS", "2"))
_executor = ThreadPoolExecutor(max_workers=JOB_WORKERS, thread_name_prefix="job-runner")

# Whole-book exports (EPUB/PDF/DOCX) each hold the entire book in memory and
# peak at 400-600 MB. On the 1 GB production VM two of them at once got the
# process OOM-killed, so by default only one export runs at a time.
EXPORT_SLOTS = int(os.environ.get("EXPORT_SLOTS", "1"))
_export_semaphore = threading.BoundedSemaphore(EXPORT_SLOTS)


class ExportBusy(Exception):
    """Raised when no export slot frees up within the caller's timeout."""


@contextmanager
def export_slot(timeout: Optional[float] = None):
    """Holds one of the EXPORT_SLOTS for the duration of the block.

    timeout=None waits indefinitely (fine for background jobs); request
    handlers should pass a timeout and turn ExportBusy into a 503.
    """
    if not _export_semaphore.acquire(timeout=timeout):
        raise ExportBusy()
    try:
        yield
    finally:
        _export_semaphore.release()

# Overridable so tests can point background jobs at the same test database
# used by the request-time `get_db` dependency override -- by default this
# is the real production scoped_session (bound at import time in
# author_server.py, same as everything else in the app).
_open_session = lambda: db_session()
_close_session = lambda db: db_session.remove()


def set_session_factory(open_session: Callable, close_session: Callable) -> None:
    """Override the session open/close hooks used by background jobs.

    Intended for tests: point background jobs at the same test-only engine
    the request-time `get_db` dependency override uses, since jobs run
    outside FastAPI's request scope and can't see `dependency_overrides`.
    """
    global _open_session, _close_session
    _open_session = open_session
    _close_session = close_session


def submit_job(fn: Callable, *args, **kwargs) -> None:
    """Runs fn(db, *args, **kwargs) on the bounded background pool.

    fn owns its own error handling and is expected to write a terminal
    status (success/failed) to whatever row it's working on -- by the time
    an unhandled exception reaches this wrapper the request has already
    returned, so there's nowhere left to surface it but the log.
    """
    def _run():
        db = _open_session()
        try:
            fn(db, *args, **kwargs)
        except Exception:
            logger.exception("Background job %s failed unexpectedly", getattr(fn, "__name__", fn))
        finally:
            _close_session(db)

    _executor.submit(_run)
