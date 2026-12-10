"""One exchange with the DGX Spark's worker, watched from another thread.

While the lane waits for the worker to open, load or answer a call, a :class:`Watch` polls in real time for the job's
cancel and reads the kernel's memory figures for pressure. Either ends the worker's whole process group at once, and
the exchange under way then raises how the worker ended; :meth:`Watch.halt` does the same from any other thread, as
the lane's watchdog does when the DGX host reclaims the GPU.
"""

import threading
import time
from collections.abc import Callable
from contextlib import suppress

from voices.domain.errors import MemoryReadingError, VoicesError
from voices.jobs.lane import Attempt
from voices.spark import lane_setup as said
from voices.spark.handover import HaltKind
from voices.spark.lane_setup import LaneSettings
from voices.spark.memory import Memory, pressure
from voices.spark.worker_process import WorkerProcess


class Watch:
    """Watch one exchange with ``worker`` for ``attempt``; ``halted`` says why the watch ended the worker, if it did."""

    def __init__(self, attempt: Attempt, worker: WorkerProcess, memory: Memory, settings: LaneSettings) -> None:
        self._attempt = attempt
        self._worker = worker
        self._memory = memory
        self._settings = settings
        self._baseline = memory.read()
        self._lock = threading.Lock()
        self.halted: tuple[HaltKind, str] | None = None

    def run[T](self, send: Callable[[], T]) -> T:
        """Run ``send`` (the exchange) in this thread while another thread watches it."""
        done = threading.Event()
        watcher = threading.Thread(target=self._watch, args=(done,), name="voices-lane-watch", daemon=True)
        watcher.start()
        try:
            return send()
        finally:
            done.set()
            watcher.join()

    def halt(self, kind: HaltKind, text: str, deadline: float | None = None) -> None:
        """End the worker now, from any thread, reaped by ``deadline`` (on ``time.monotonic``; ``stop_within`` from
        now when None); the first reason given stands."""
        with self._lock:
            if self.halted is None:
                self.halted = (kind, text)
        with suppress(VoicesError):
            self._worker.stop(time.monotonic() + self._settings.stop_within if deadline is None else deadline)

    def pressure(self) -> str | None:
        """Why memory is too tight to go on since the exchange began, in plain words, or None."""
        try:
            return pressure(self._baseline, self._memory.read())
        except MemoryReadingError:
            return "Voices can no longer read this machine's memory figures"

    def _watch(self, done: threading.Event) -> None:
        next_read = time.monotonic() + self._settings.memory_every
        while not done.wait(self._settings.watch_every):
            if self._attempt.cancelled.is_set():
                self.halt("cancelled", said.CANCELLED_RUNNING)
                return
            if time.monotonic() >= next_read:
                next_read += self._settings.memory_every
                why = self.pressure()
                if why is not None:
                    self.halt("memory", said.pressured(why))
                    return
