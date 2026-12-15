"""The single background worker and process-level single-instance guard."""

from __future__ import annotations

import contextlib
import fcntl
import logging
import os
import threading
import time
from pathlib import Path

from ..sanitize import safe_error
from .runners import RunnerDeps, run_job
from .subtitle_jobs import reconcile_deletions

log = logging.getLogger(__name__)


class InstanceLockError(RuntimeError):
    pass


class InstanceLock:
    """Exclusive ``flock`` on a file in the (local) data directory.

    The kernel releases the lock when the process dies, so a crashed instance
    never blocks a restart, while two live instances can never share the
    database and run overlapping workers.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self._fd: int | None = None

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            raise InstanceLockError(
                "Another Subtitle Translator instance is already using this data directory"
            ) from exc
        os.ftruncate(fd, 0)
        os.write(fd, str(os.getpid()).encode())
        self._fd = fd

    def release(self) -> None:
        if self._fd is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            with contextlib.suppress(OSError):
                os.close(self._fd)
            self._fd = None


class Worker:
    """Runs one job at a time, in FIFO order, in a dedicated thread."""

    def __init__(self, deps: RunnerDeps) -> None:
        self.deps = deps
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self.current_job_id: int | None = None
        self.last_heartbeat: float = 0.0

    @property
    def alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self.alive:
            return
        self.deps.stop_event.clear()
        self._thread = threading.Thread(target=self._loop, name="job-worker", daemon=True)
        self._thread.start()

    def wake(self) -> None:
        self._wake.set()

    def stop(self, timeout: float = 90.0) -> bool:
        """Ask the running job to stop at its next safe point and wait for it."""
        self.deps.stop_event.set()
        self._wake.set()
        if self._thread is None:
            return True
        self._thread.join(timeout)
        return not self._thread.is_alive()

    def run_once(self) -> bool:
        """Claim and run one job synchronously (used by tests). Returns False if idle."""
        job = self.deps.store.claim_next()
        if job is None:
            return False
        self._run(job)
        return True

    def _run(self, job: dict) -> None:
        self.current_job_id = job["id"]
        try:
            run_job(self.deps, job)
        except Exception as exc:  # noqa: BLE001 - never let the worker die
            log.exception("Unhandled worker error for job %s", job["id"])
            with contextlib.suppress(Exception):
                self.deps.store.event(job["id"], "error", f"Worker error: {safe_error(exc)}")
                self.deps.store.transition(job["id"], "failed", error=safe_error(exc))
        finally:
            self.current_job_id = None

    def _loop(self) -> None:
        log.info("Job worker started")
        try:
            # Here, not during startup: it needs the NAS and must not overlap a job.
            reconciled = reconcile_deletions(self.deps)
            if reconciled:
                log.warning("Reconciled %d interrupted subtitle deletion(s)", reconciled)
        except Exception:  # noqa: BLE001 - best effort; Resume repeats the checks
            log.exception("Could not reconcile interrupted subtitle deletions")
        while not self.deps.stop_event.is_set():
            self.last_heartbeat = time.time()
            try:
                job = self.deps.store.claim_next()
            except Exception:  # noqa: BLE001
                log.exception("Could not claim a job")
                job = None
            if job is None:
                self._wake.wait(2.0)
                self._wake.clear()
                continue
            self._run(job)
        log.info("Job worker stopped")
