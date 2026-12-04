"""The per-adapter worker process.

Runs in a child process that owns exactly one USB card. It builds the real chip ``Driver``
(opening the device here -- handles never cross the process boundary), runs that driver's own
asyncio loop + RX threads, and bridges it to the main process over two queues:

* ``cmd_q`` (main -> worker): ``ipc.Command`` messages. A dedicated reader thread drains it and
  schedules the matching coroutine on this process's loop; each one answers with an ``ipc.Reply``
  carrying the command's cid. ``ipc.Shutdown`` closes the card and ends the loop.
* ``evt_q`` (worker -> main): the parsed-frame stream (``ipc.RxPacket``) plus ``ipc.AckObserved``,
  ``ipc.DeviceLost``, ``ipc.Progress`` and the ``ipc.Reply`` results.

The whole point: the CPU-heavy 802.11 parse that produces each ``Packet`` runs *here*, on this
process's core, instead of competing for the main loop's core with the UI.

``run_worker`` is the process entry point; ``make_driver`` is a picklable zero-arg callable that
constructs the driver inside the child (``open_real_driver`` for production, a fake in tests).
"""
from __future__ import annotations

import asyncio
import queue
import threading
from typing import Callable

from airscope.chips.driver import Driver
from airscope.device.mp import ipc


def run_worker(make_driver: Callable[[], Driver], cmd_q, evt_q) -> None:
    """Child-process entry point. Never raises into the parent: a construction/loop failure is
    reported as an ``ipc.DeviceLost`` so the proxy fires the disconnect path instead of the
    child dying silently."""
    try:
        asyncio.run(_amain(make_driver, cmd_q, evt_q))
    except BaseException as e:   # noqa: BLE001 - last line before the process exits
        _safe_put(evt_q, ipc.DeviceLost(error=f"worker crashed: {e!r}"))


async def _amain(make_driver: Callable[[], Driver], cmd_q, evt_q) -> None:
    loop = asyncio.get_running_loop()
    driver = make_driver()                 # opens the USB device in this process
    _wire_streams(driver, evt_q)
    stop = asyncio.Event()

    reader = threading.Thread(
        target=_command_reader, args=(cmd_q, evt_q, driver, loop, stop),
        name="mp-worker-cmd-reader", daemon=True)
    reader.start()
    await stop.wait()                      # set by the Shutdown handler after driver.close()


def _wire_streams(driver: Driver, evt_q) -> None:
    """Point the driver's RX / disconnect / ACK streams at the event queue. These callbacks fire
    on the driver's own RX thread; ``Queue.put`` is thread-safe, so they enqueue directly."""
    driver.register_rx_callback(lambda pkt: _safe_put(evt_q, ipc.RxPacket(pkt=pkt)))
    driver.register_disconnect_callback(
        lambda exc=None: _safe_put(evt_q, ipc.DeviceLost(error=repr(exc) if exc else "device lost")))

    # Mirror each counted ACK to the main-side tally without reaching into driver internals:
    # wrap record_ack and emit AckObserved only when the driver actually incremented the RA's
    # count (so the main proxy's acks_seen() matches this driver's, approximately and live).
    orig_record_ack = driver.record_ack

    def record_ack_hook(frame: bytes) -> None:
        ra = bytes(frame[4:10]) if len(frame) >= 10 else b""
        before = driver.acks_seen(ra) if ra else 0
        orig_record_ack(frame)
        if ra and driver.acks_seen(ra) > before:
            _safe_put(evt_q, ipc.AckObserved(mac=ra))

    driver.record_ack = record_ack_hook   # type: ignore[method-assign]


def _command_reader(cmd_q, evt_q, driver: Driver, loop: asyncio.AbstractEventLoop,
                    stop: asyncio.Event) -> None:
    """Blocking drain of the command queue (own thread), scheduling each command's coroutine on
    the worker loop. Shutdown is awaited (card closed cleanly) before the thread returns."""
    while True:
        try:
            cmd = cmd_q.get(timeout=0.25)
        except (queue.Empty, OSError):
            continue
        if isinstance(cmd, ipc.Shutdown):
            fut = asyncio.run_coroutine_threadsafe(_do_shutdown(driver, stop), loop)
            try:
                fut.result(timeout=10)
            except Exception:   # noqa: BLE001 - shutdown is best-effort
                loop.call_soon_threadsafe(stop.set)
            return
        asyncio.run_coroutine_threadsafe(_dispatch(cmd, driver, evt_q), loop)


async def _do_shutdown(driver: Driver, stop: asyncio.Event) -> None:
    try:
        await driver.close()
    except Exception:   # noqa: BLE001 - closing a half-dead card must not wedge exit
        pass
    stop.set()


async def _dispatch(cmd: ipc.Command, driver: Driver, evt_q) -> None:
    """Run one command on the driver and answer with its Reply (the same cid). A driver
    exception becomes ``ok=False`` + ``error`` so the awaiting proxy call re-raises, exactly as
    an in-process driver error would propagate."""
    try:
        value = await _call(cmd, driver, evt_q)
        _safe_put(evt_q, ipc.Reply(cid=cmd.cid, ok=True, value=value))
    except Exception as e:   # noqa: BLE001 - forwarded to the caller via Reply.error
        _safe_put(evt_q, ipc.Reply(cid=cmd.cid, ok=False, error=repr(e)))


async def _call(cmd: ipc.Command, driver: Driver, evt_q):
    if isinstance(cmd, ipc.Connect):
        def progress(pct: float, msg: str) -> None:
            _safe_put(evt_q, ipc.Progress(cid=cmd.cid, percentage=pct, message=msg))
        ok = await driver.connect(progress_cb=progress)
        # Bundle the post-connect state the proxy mirrors (the card's MAC is read during
        # bring-up and attributes don't cross on their own) into the single Connect reply.
        return {
            "ok": ok,
            "mac_address": driver.mac_address,
            "product_name": getattr(driver, "product_name", None),
            "is_warm": getattr(driver, "is_warm", False),
        }
    if isinstance(cmd, ipc.SetChannel):
        return await driver.set_channel(cmd.channel, scan=cmd.scan)
    if isinstance(cmd, ipc.Close):
        return await driver.close()
    if isinstance(cmd, ipc.CheckTxCapability):
        return await driver.check_tx_capability()
    if isinstance(cmd, ipc.InjectFrame):
        return await driver.inject_frame(cmd.frame_bytes)
    if isinstance(cmd, ipc.InjectFrameSlowRetry):
        return await driver.inject_frame_slow_retry(
            cmd.frame_bytes, timeout=cmd.timeout, max_resends=cmd.max_resends)
    if isinstance(cmd, ipc.EnableRxAcks):
        return await driver.enable_rx_acks()
    if isinstance(cmd, ipc.DisableRxAcks):
        return await driver.disable_rx_acks()
    if isinstance(cmd, ipc.EnterActiveMonitor):
        return await driver.enter_active_monitor(cmd.mac, cmd.bssid)
    if isinstance(cmd, ipc.ExitActiveMonitor):
        return await driver.exit_active_monitor()
    raise TypeError(f"worker got an unknown command: {cmd!r}")


def _safe_put(evt_q, event: ipc.Event) -> None:
    """Enqueue an event, swallowing the queue-closed error that races a shutdown."""
    try:
        evt_q.put(event)
    except (ValueError, OSError, AssertionError):
        pass


def open_real_driver(device_id) -> Driver:
    """Production ``make_driver``: construct the chip driver for ``device_id`` inside the worker
    process. Imported lazily so the heavy device/USB stack is loaded in the child, not pulled
    into the parent at pickle time. ``device_id`` must be picklable (it is a plain DeviceID).

    NOTE: the USB-bring-up path here can only be exercised on real hardware; the mocked suite
    drives ``run_worker`` with a fake ``make_driver`` instead.
    """
    from airscope.device.manager import resolve_driver

    dev = _find_device(device_id)
    if dev is None:
        raise RuntimeError(f"adapter {device_id!r} not found on the USB bus in worker")
    got = resolve_driver(device_id.vid, device_id.pid, dev)
    if got is None:
        raise RuntimeError(f"no driver claims {device_id.vid:#06x}:{device_id.pid:#06x}")
    driver_cls, _key = got
    return driver_cls.from_usb_device(dev, device_id)


def _find_device(device_id):
    """Locate the exact USB node for ``device_id`` (bus+address when known, else first VID:PID).
    Mirrors the device-layer enumeration (``libusb_package`` backend + ``usb.core.find``)."""
    import libusb_package
    import usb.core

    backend = libusb_package.get_libusb1_backend()
    bus = getattr(device_id, "bus", None)
    addr = getattr(device_id, "address", None)
    for dev in usb.core.find(find_all=True, backend=backend,
                             idVendor=device_id.vid, idProduct=device_id.pid):
        if bus is None or addr is None or (dev.bus == bus and dev.address == addr):
            return dev
    return None
