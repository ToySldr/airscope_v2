"""Shared RX reader thread for USB bulk-IN drivers."""
from __future__ import annotations

import asyncio
import logging
import threading
import time
from typing import Callable, Optional

from airscope.errors import is_device_gone

logger = logging.getLogger(__name__)

DROP_LOG_PERIOD = 2.0  # Log drop/shed errors once every (seconds)
PAUSE_POLL = 0.003     # wait while paused (seconds)
MAX_BATCH_SIZE = 64    # frame buffers per batch
MAX_BATCH_WAIT = 0.1   # wait time per batch
MAX_BACKLOG = 2048     # hard cap on in-flight buffers (produced - consumed)
SHED_BACKLOG = 1024    # soft cap: above this, shed low-value buffers first (if a classifier is set)


class RxReaderThread:
    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        read_once: Callable[[], Optional[bytes]],
        dispatch: Callable[[bytes], None],
        *,
        name: str = "rx",
        max_errors: int = 5,
        on_fatal: Optional[Callable[[Exception], None]] = None,
        classify: Optional[Callable[[object], bool]] = None,
    ) -> None:
        self._loop = loop
        self._read_once = read_once
        self._dispatch = dispatch
        self._name = name
        self._max_errors = max_errors
        self._on_fatal = on_fatal  # fires on unplug, wedged errors
        # Returns True if a buffer must be kept under backlog pressure (e.g. EAPOL/
        # handshake/data); False for sheddable bulk (beacons/probes). None => keep all.
        self._classify = classify

        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._pause_req = threading.Event()
        self._paused = threading.Event()
        self._fatal_fired = False
        self._bufs_produced = 0  # total buffers sent to be dispatched
        self._bufs_consumed = 0  # total buffers dispatched
        self._dropped = 0        # hard-dropped (over MAX_BACKLOG)
        self._shed = 0           # load-shed low-value buffers (over SHED_BACKLOG)
        self._next_drop_log = 0.0
        self._next_shed_log = 0.0

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._run, name=self._name, daemon=True)
        self._thread.start()
        logger.debug(f"[{self._name}] RX reader thread started")

    async def stop(self, join_timeout: float = 1.5, *, require_exit: bool = False) -> None:
        """Stop RX; optionally require confirmed thread termination."""
        self._running = False
        t = self._thread
        if t is None:
            return

        await self._loop.run_in_executor(None, t.join, join_timeout)

        if t.is_alive() and require_exit:
            raise TimeoutError(
                f"[{self._name}] RX thread still alive; USB release blocked"
            )

        self._thread = None

    @property
    def running(self) -> bool:
        return self._running

    def pause(self, wait_timeout: float = 0.25) -> bool:
        """Stop issuing bulk-IN reads and block until the reader is idle."""
        self._pause_req.set()
        if not self._running:
            return True
        return self._paused.wait(wait_timeout)

    def resume(self) -> None:
        """The reader resumes bulk-IN reads on its next loop."""
        self._paused.clear()
        self._pause_req.clear()

    # -- thread side ---------------------------------------------------------

    def _run(self) -> None:
        """Loops over blocking reads, batches & submits buffers."""
        consec_errors = 0
        batch: list[bytes] = []
        next_drain = time.monotonic() + MAX_BATCH_WAIT
        while self._running:
            if self._pause_req.is_set():
                self._paused.set()
                time.sleep(PAUSE_POLL)
                continue
            try:
                buf = self._read_once()
            except Exception as e:
                consec_errors += 1
                if self._is_fatal(e, consec_errors):
                    break
                time.sleep(0.01)
                continue
            consec_errors = 0
            if buf:
                batch.append(buf)
            elif not batch:
                continue  # discard "falsy" buffers
            now = time.monotonic()
            if len(batch) < MAX_BATCH_SIZE and now < next_drain:
                continue  # batch not full, still have time

            next_drain = now + MAX_BATCH_WAIT

            backlog = self._bufs_produced - self._bufs_consumed

            # Soft cap: the consumer is falling behind. Shed low-value buffers
            # (beacons/probes) but keep the ones that matter (EAPOL/handshake/data),
            # so overload never costs us a capture-critical frame.
            if backlog >= SHED_BACKLOG and self._classify is not None:
                kept = [b for b in batch if self._keep(b)]
                shed = len(batch) - len(kept)
                if shed:
                    self._shed += shed
                    if now >= self._next_shed_log:
                        self._next_shed_log = now + DROP_LOG_PERIOD
                        logger.warning(
                            f"[{self._name}] RX load-shed {self._shed} total "
                            f"(backlog {backlog}; keeping priority frames)")
                batch = kept

            # Hard cap: still over the limit (even priority frames can't drain).
            # Last-resort drop of whatever is left.
            if self._bufs_produced - self._bufs_consumed >= MAX_BACKLOG:
                self._dropped += len(batch)
                if now >= self._next_drop_log:
                    self._next_drop_log = now + DROP_LOG_PERIOD
                    logger.error(f"[{self._name}] RX dropped, {self._dropped} total (backlog full)")
                batch = []
                continue

            # Submit the batch
            if batch:
                self._bufs_produced += len(batch)
                self._loop.call_soon_threadsafe(self._dispatch_batch, batch)
            batch = []
        if self._dropped or self._shed:
            logger.error(
                f"[{self._name}] RX reader stopped: {self._dropped} buffers dropped, "
                f"{self._shed} load-shed total")
        logger.debug(f"[{self._name}] RX reader thread stopped")

    def _keep(self, buf: object) -> bool:
        """True if the classifier marks this buffer as must-keep. On any error,
        keep it (never shed a frame we failed to classify)."""
        try:
            return bool(self._classify(buf))  # type: ignore[misc]
        except Exception:
            return True

    def _is_fatal(self, e: Exception, consec_errors: int) -> bool:
        logger.warning(f"[{self._name}] read failed ({consec_errors}/{self._max_errors}): {e}")
        if is_device_gone(e):
            logger.error(f"[{self._name}] device gone: {e}")
            self._fire_fatal(e)  # unplugged
            return True
        if consec_errors >= self._max_errors:
            logger.error(f"[{self._name}] giving up after {consec_errors} consecutive errors")
            self._fire_fatal(e)  # error streak
            return True
        return False

    def _fire_fatal(self, exc: Exception) -> None:
        if self._fatal_fired or self._on_fatal is None:
            return
        self._fatal_fired = True
        self._loop.call_soon_threadsafe(self._on_fatal, exc)

    # -- loop side -----------------------------------------------------------

    def _dispatch_batch(self, batch: list[bytes]) -> None:
        self._bufs_consumed += len(batch)
        for buf in batch:
            try:
                self._dispatch(buf)
            except Exception:
                logger.exception(f"[{self._name}] dispatch raised")
