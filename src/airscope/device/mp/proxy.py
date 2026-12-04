"""The main-process stand-in for a card driven in a worker process.

``RemoteDriverProxy`` is a ``Driver`` that owns no USB handle. It spawns one worker process
(``worker.run_worker``) that opens the real card and runs its parse loop, and forwards the
``Driver`` surface across two queues:

* each async call (``connect``, ``set_channel``, ``inject_frame`` ...) becomes an ``ipc.Command``
  with a fresh ``cid``; the awaiting coroutine parks on a future the ``Reply`` with that cid
  resolves. The **public** TX/ACK methods are forwarded whole, so the base-class logic (seq
  stamping, ACK arming, the slow-retry loop) runs in the worker next to the card, not here.
* a reader thread drains the worker's event stream and hands each event to the main asyncio loop
  via ``call_soon_threadsafe``: ``RxPacket`` -> the registered rx callback, ``AckObserved`` -> a
  local per-mac tally (so the synchronous ``acks_seen`` the WPS campaign polls never blocks on
  IPC), ``Progress`` -> the connect progress_cb, ``DeviceLost`` -> the disconnect callback.

Static capability flags (``AP_MODE``, ``FAKE_MAC``, ``SUPPORTED_CHANNELS`` ...) are copied from
the real driver *class* in this process, so ``WlanInterface.supports_ap_mode`` and channel
planning keep working with no IPC.
"""
from __future__ import annotations

import asyncio
import functools
import itertools
import queue
import threading
from typing import Any, Callable, Optional

from airscope.chips.driver import Driver, ProgressCallback
from airscope.device.mp import ipc
from airscope.device.mp.worker import open_real_driver, run_worker

# Class-level flags copied onto the instance from the real driver class at construction.
_MIRRORED_FLAGS = (
    "SUPPORTED_CHANNELS", "FAKE_MAC", "AP_MODE", "CONFLICTING_LINUX_MODULES",
    "LINUX_REPLUG_AFTER_MODPROBE", "DEVICE_REENUMERATES", "MAX_ACK_DELAY",
)


class RemoteDriverProxy(Driver):
    """A ``Driver`` whose real implementation lives in a worker process."""

    # Placeholder so ``Driver.__init_subclass__`` is satisfied; the real per-card value is
    # copied onto each instance from the wrapped driver class in ``__init__``.
    SUPPORTED_CHANNELS: list[int] = []

    def __init__(self, real_cls: type[Driver],
                 make_driver: Callable[[], Driver], *, mp_context=None) -> None:
        super().__init__()
        self._real_cls = real_cls
        self._make_driver = make_driver
        for flag in _MIRRORED_FLAGS:
            setattr(self, flag, getattr(real_cls, flag))
        self.mac_address = None
        self.product_name = getattr(real_cls, "product_name", None)
        self.is_warm = False

        import multiprocessing as mp
        self._ctx = mp_context or mp.get_context("spawn")
        self._cmd_q = self._ctx.Queue()
        self._evt_q = self._ctx.Queue()
        self._proc = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._reader: Optional[threading.Thread] = None
        self._reader_stop = threading.Event()
        self._cid = itertools.count(1)
        self._pending: dict[int, asyncio.Future] = {}
        self._progress_cbs: dict[int, ProgressCallback] = {}
        self._rx_cb: Optional[Callable[[Any], None]] = None
        self._disconnect_cb: Optional[Callable[[], None]] = None
        self._local_acks: dict[bytes, int] = {}
        self._closed = False
        self._device_lost_fired = False

    @classmethod
    def for_device(cls, real_cls: type[Driver], device_id, *, mp_context=None) -> "RemoteDriverProxy":
        """Production constructor: wrap ``real_cls`` for ``device_id``. The worker re-opens the
        card itself (handles never cross), so only the picklable ``device_id`` is captured."""
        make_driver = functools.partial(open_real_driver, device_id)
        return cls(real_cls, make_driver, mp_context=mp_context)

    @classmethod
    def from_usb_device(cls, dev, id_entry) -> "Driver":   # pragma: no cover - not the entry point
        raise NotImplementedError(
            "Build a RemoteDriverProxy with RemoteDriverProxy.for_device(real_cls, device_id); "
            "the worker opens the USB device, so the main process never holds a handle.")

    # ---- lifecycle --------------------------------------------------------

    def _start(self) -> None:
        if self._proc is not None:
            return
        self._proc = self._ctx.Process(
            target=run_worker, args=(self._make_driver, self._cmd_q, self._evt_q),
            name="airscope-mp-worker", daemon=True)
        self._proc.start()
        self._reader = threading.Thread(
            target=self._reader_loop, name="airscope-mp-evt-reader", daemon=True)
        self._reader.start()

    def register_rx_callback(self, cb: Callable[[Any], None]) -> None:
        self._rx_cb = cb

    def register_disconnect_callback(self, cb: Callable[[], None]) -> None:
        self._disconnect_cb = cb

    async def connect(self, progress_cb: Optional[ProgressCallback] = None) -> bool:
        self._loop = asyncio.get_running_loop()
        self._start()
        cid = next(self._cid)
        if progress_cb is not None:
            self._progress_cbs[cid] = progress_cb
        fut = self._loop.create_future()
        self._pending[cid] = fut
        self._cmd_q.put(ipc.Connect(cid=cid))
        try:
            state = await fut
        finally:
            self._pending.pop(cid, None)
            self._progress_cbs.pop(cid, None)
        if isinstance(state, dict):
            self.mac_address = state.get("mac_address")
            self.product_name = state.get("product_name")
            self.is_warm = bool(state.get("is_warm"))
            return bool(state.get("ok"))
        return bool(state)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            if self._proc is not None and self._proc.is_alive():
                self._cmd_q.put(ipc.Shutdown(cid=next(self._cid)))
        except (ValueError, OSError):
            pass
        if self._loop is not None:
            await self._loop.run_in_executor(None, self._join_worker)
        else:
            self._join_worker()
        self._reader_stop.set()

    def _join_worker(self) -> None:
        proc = self._proc
        if proc is None:
            return
        proc.join(timeout=10)
        if proc.is_alive():
            proc.terminate()
            proc.join(timeout=5)

    # ---- forwarded driver calls ------------------------------------------

    async def _request(self, make_cmd: Callable[[int], ipc.Command]) -> Any:
        if self._loop is None:
            self._loop = asyncio.get_running_loop()
        if self._proc is None or not self._proc.is_alive():
            raise RuntimeError("worker process is not running")
        cid = next(self._cid)
        fut = self._loop.create_future()
        self._pending[cid] = fut
        self._cmd_q.put(make_cmd(cid))
        try:
            return await fut
        finally:
            self._pending.pop(cid, None)

    async def set_channel(self, channel: int, scan: bool = False) -> bool:
        return await self._request(lambda cid: ipc.SetChannel(cid=cid, channel=channel, scan=scan))

    async def check_tx_capability(self) -> tuple[bool, str]:
        return await self._request(lambda cid: ipc.CheckTxCapability(cid=cid))

    async def inject_frame(self, frame_bytes: bytes) -> bool:
        return await self._request(lambda cid: ipc.InjectFrame(cid=cid, frame_bytes=bytes(frame_bytes)))

    async def inject_frame_slow_retry(self, frame_bytes: bytes,
                                      timeout: Optional[float] = None,
                                      max_resends: int = 0) -> bool:
        return await self._request(lambda cid: ipc.InjectFrameSlowRetry(
            cid=cid, frame_bytes=bytes(frame_bytes), timeout=timeout, max_resends=max_resends))

    async def enable_rx_acks(self) -> None:
        self._local_acks.clear()   # mirror the worker driver's reset
        await self._request(lambda cid: ipc.EnableRxAcks(cid=cid))

    async def disable_rx_acks(self) -> None:
        await self._request(lambda cid: ipc.DisableRxAcks(cid=cid))

    def acks_seen(self, mac: Optional[bytes]) -> int:
        """Synchronous, served from the local tally fed by ``AckObserved`` events -- no IPC."""
        return self._local_acks.get(bytes(mac), 0) if mac is not None else 0

    async def enter_active_monitor(self, mac: bytes, bssid: Optional[bytes] = None) -> bytes:
        return await self._request(lambda cid: ipc.EnterActiveMonitor(
            cid=cid, mac=bytes(mac), bssid=bytes(bssid) if bssid is not None else None))

    async def exit_active_monitor(self) -> None:
        await self._request(lambda cid: ipc.ExitActiveMonitor(cid=cid))

    # ---- event pump (reader thread -> main loop) -------------------------

    def _reader_loop(self) -> None:
        while not self._reader_stop.is_set():
            try:
                ev = self._evt_q.get(timeout=0.25)
            except queue.Empty:
                if self._proc is not None and not self._proc.is_alive() and not self._closed:
                    self._post(self._on_device_lost, "worker process exited unexpectedly")
                    return
                continue
            except (OSError, ValueError):
                return
            self._post(self._dispatch_event, ev)

    def _post(self, fn: Callable[..., None], *args: Any) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(fn, *args)
        except RuntimeError:
            pass   # loop shut down between the check and the call

    def _dispatch_event(self, ev: ipc.Event) -> None:
        if isinstance(ev, ipc.Reply):
            fut = self._pending.get(ev.cid)
            if fut is not None and not fut.done():
                if ev.ok:
                    fut.set_result(ev.value)
                else:
                    fut.set_exception(RuntimeError(ev.error or "worker command failed"))
        elif isinstance(ev, ipc.RxPacket):
            if self._rx_cb is not None:
                self._rx_cb(ev.pkt)
        elif isinstance(ev, ipc.AckObserved):
            self._local_acks[ev.mac] = self._local_acks.get(ev.mac, 0) + 1
        elif isinstance(ev, ipc.Progress):
            cb = self._progress_cbs.get(ev.cid)
            if cb is not None:
                cb(ev.percentage, ev.message)
        elif isinstance(ev, ipc.DeviceLost):
            self._on_device_lost(ev.error)

    def _on_device_lost(self, error: str) -> None:
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(RuntimeError(f"device lost: {error}"))
        self._pending.clear()
        if not self._device_lost_fired:
            self._device_lost_fired = True
            cb = self._disconnect_cb
            if cb is not None:
                cb()

    # ---- abstract privates: never reached (public callers are overridden) --

    async def _inject_frame(self, frame_bytes: bytes) -> bool:   # pragma: no cover
        raise AssertionError("RemoteDriverProxy forwards inject_frame to the worker")

    def _stamp_tx_seq(self, frame_bytes: bytes) -> bytes:   # pragma: no cover
        raise AssertionError("the worker's driver stamps the TX sequence")

    async def _enable_rx_acks(self) -> None:   # pragma: no cover
        raise AssertionError("RemoteDriverProxy forwards enable_rx_acks to the worker")

    async def _disable_rx_acks(self) -> None:   # pragma: no cover
        raise AssertionError("RemoteDriverProxy forwards disable_rx_acks to the worker")
