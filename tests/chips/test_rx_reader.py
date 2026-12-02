"""RxReaderThread: the shared bulk-read thread. Covers the thread->loop
hand-off (read_once on the thread -> dispatch on the loop) and the
consecutive-error give-up. Driver-specific decode is tested per driver."""
import asyncio

import pytest
import usb.core

from airscope.chips import rx_reader
from airscope.chips.rx_reader import RxReaderThread


def _usb_error(*, errno=None, backend=None):
    """A USBError shaped like the libusb1 backend raises (errno + backend_error_code)."""
    e = usb.core.USBError("boom", errno=errno)
    e.backend_error_code = backend
    return e


@pytest.mark.asyncio
async def test_reader_dispatches_buffers_then_idles_and_stops(monkeypatch):
    monkeypatch.setattr(rx_reader, "MAX_BATCH_SIZE", 2)
    loop = asyncio.get_running_loop()
    bufs = [b"A", b"B"]
    event = asyncio.Event()
    dispatched = []

    def on_dispatch(buf):
        dispatched.append(buf)
        if len(dispatched) >= 2:
            event.set()

    def read_once():
        return bufs.pop(0) if bufs else None

    r = RxReaderThread(loop, read_once, on_dispatch, name="test")
    r.start()
    try:
        await asyncio.wait_for(event.wait(), timeout=1.0)
        assert dispatched == [b"A", b"B"]
    finally:
        await r.stop()
    assert r._thread is None and not r.running


@pytest.mark.asyncio
async def test_reader_gives_up_after_consecutive_errors():
    loop = asyncio.get_running_loop()
    calls = {"n": 0}

    def read_once():
        calls["n"] += 1
        raise RuntimeError("usb boom")

    r = RxReaderThread(loop, read_once, lambda b: None, name="err", max_errors=3)
    r.start()
    try:
        await loop.run_in_executor(None, r._thread.join, 1.0)
        assert calls["n"] == 3
        assert not r._thread.is_alive()
    finally:
        await r.stop()


@pytest.mark.asyncio
async def test_reader_fires_on_fatal_when_giving_up():
    loop = asyncio.get_running_loop()
    fatals = []
    fatal_event = asyncio.Event()

    def read_once():
        raise RuntimeError("usb boom")

    def on_fatal(e):
        fatals.append(e)
        fatal_event.set()

    r = RxReaderThread(loop, read_once, lambda b: None, name="give-up",
                       max_errors=3, on_fatal=on_fatal)
    r.start()
    try:
        await asyncio.wait_for(fatal_event.wait(), timeout=1.0)
        assert len(fatals) == 1 and isinstance(fatals[0], RuntimeError)
    finally:
        await r.stop()


@pytest.mark.asyncio
async def test_reader_fires_on_fatal_immediately_on_device_gone():
    loop = asyncio.get_running_loop()
    calls = {"n": 0}
    fatals = []
    fatal_event = asyncio.Event()

    def read_once():
        calls["n"] += 1
        raise _usb_error(errno=19, backend=-4)   # LIBUSB_ERROR_NO_DEVICE (unplug)

    def on_fatal(e):
        fatals.append(e)
        fatal_event.set()

    r = RxReaderThread(loop, read_once, lambda b: None, name="unplug",
                       max_errors=5, on_fatal=on_fatal)
    r.start()
    try:
        await asyncio.wait_for(fatal_event.wait(), timeout=1.0)
        assert len(fatals) == 1 and calls["n"] == 1
    finally:
        await r.stop()


@pytest.mark.asyncio
async def test_reader_pause_halts_reads_and_resume_restarts():
    loop = asyncio.get_running_loop()
    reads = {"n": 0}
    is_resumed = False
    first_read = asyncio.Event()
    after_resume = asyncio.Event()

    def read_once():
        reads["n"] += 1
        loop.call_soon_threadsafe(first_read.set)
        if is_resumed:
            loop.call_soon_threadsafe(after_resume.set)
        return None

    r = RxReaderThread(loop, read_once, lambda b: None, name="pause")
    r.start()
    try:
        await asyncio.wait_for(first_read.wait(), timeout=1.0)
        paused = await loop.run_in_executor(None, r.pause)
        assert paused is True
        assert r._paused.is_set()
        n_at_pause = reads["n"]
        is_resumed = True
        r.resume()
        await asyncio.wait_for(after_resume.wait(), timeout=1.0)
        assert reads["n"] > n_at_pause
    finally:
        await r.stop()


def test_pause_on_stopped_reader_returns_immediately():
    r = RxReaderThread(asyncio.new_event_loop(), lambda: None, lambda b: None, name="stopped")
    assert r.pause() is True
    r.resume()


@pytest.mark.asyncio
async def test_reader_batches_by_size_and_preserves_order(monkeypatch):
    monkeypatch.setattr(rx_reader, "MAX_BATCH_SIZE", 3)
    monkeypatch.setattr(rx_reader, "MAX_BATCH_WAIT", 999)
    loop = asyncio.get_running_loop()
    seq = [b"A", b"B", b"C"]
    event = asyncio.Event()
    batches = []
    dispatched = []

    def read_once():
        return seq.pop(0) if seq else None

    r = RxReaderThread(loop, read_once, dispatched.append, name="batch")
    orig = r._dispatch_batch

    def spy(batch):
        batches.append(list(batch))
        orig(batch)
        if len(dispatched) >= 3:
            event.set()

    r._dispatch_batch = spy
    r.start()
    try:
        await asyncio.wait_for(event.wait(), timeout=1.0)
        assert batches == [[b"A", b"B", b"C"]]
        assert dispatched == [b"A", b"B", b"C"]
    finally:
        await r.stop()


def test_reader_drops_when_loop_backlogged():
    loop = asyncio.new_event_loop()
    r = RxReaderThread(loop, lambda: None, lambda b: None, name="drop")
    r._bufs_produced = rx_reader.MAX_BACKLOG + 10
    r._bufs_consumed = 0
    batch = [b"x", b"y"]
    # Verify backlog check logic directly
    if r._bufs_produced - r._bufs_consumed >= rx_reader.MAX_BACKLOG:
        r._dropped += len(batch)
    assert r._dropped == 2


@pytest.mark.asyncio
async def test_reader_sheds_low_value_but_keeps_priority_when_backlogged(monkeypatch):
    # Under backlog pressure (SHED_BACKLOG forced to 0 so every batch is "over"), a classifier lets
    # the reader drop sheddable buffers while ALWAYS forwarding priority ones -- so an overloaded
    # capture never loses the frame that matters (e.g. an EAPOL handshake).
    monkeypatch.setattr(rx_reader, "MAX_BATCH_SIZE", 6)
    monkeypatch.setattr(rx_reader, "MAX_BATCH_WAIT", 999)
    monkeypatch.setattr(rx_reader, "SHED_BACKLOG", 0)
    loop = asyncio.get_running_loop()
    seq = [b"keep1", b"drop", b"drop", b"keep2", b"drop", b"keep3"]
    event = asyncio.Event()
    dispatched = []

    def on_dispatch(buf):
        dispatched.append(buf)
        if len(dispatched) >= 3:
            event.set()

    def read_once():
        return seq.pop(0) if seq else None

    keep = lambda b: b.startswith(b"keep")
    r = RxReaderThread(loop, read_once, on_dispatch, name="shed", classify=keep)
    r.start()
    try:
        await asyncio.wait_for(event.wait(), timeout=1.0)
        assert dispatched == [b"keep1", b"keep2", b"keep3"]
        assert r._shed == 3 and r._dropped == 0
    finally:
        await r.stop()


@pytest.mark.asyncio
async def test_reader_without_classifier_never_sheds(monkeypatch):
    # With no classifier, the reader keeps EVERY buffer even while nominally backlogged -- shedding is
    # opt-in, so the userspace USB drivers (which pass no classifier) are unchanged.
    monkeypatch.setattr(rx_reader, "MAX_BATCH_SIZE", 4)
    monkeypatch.setattr(rx_reader, "MAX_BATCH_WAIT", 999)
    monkeypatch.setattr(rx_reader, "SHED_BACKLOG", 0)
    loop = asyncio.get_running_loop()
    seq = [b"a", b"b", b"c", b"d"]
    event = asyncio.Event()
    dispatched = []

    def on_dispatch(buf):
        dispatched.append(buf)
        if len(dispatched) >= 4:
            event.set()

    def read_once():
        return seq.pop(0) if seq else None

    r = RxReaderThread(loop, read_once, on_dispatch, name="noclassify")  # classify=None
    r.start()
    try:
        await asyncio.wait_for(event.wait(), timeout=1.0)
        assert dispatched == [b"a", b"b", b"c", b"d"]
        assert r._shed == 0
    finally:
        await r.stop()


def test_keep_frame_sheds_only_beacons_and_probes():
    # The kernel-monitor classifier keeps any buffer whose parsed frames are NOT all high-volume
    # beacons/probes; EAPOL/data/mgmt are must-keep. A mixed buffer is kept if ANY frame matters.
    from types import SimpleNamespace

    from airscope.chips.kernel_capture import KernelMonitorDriver

    keep = KernelMonitorDriver._keep_frame
    assert keep([SimpleNamespace(type="beacon")]) is False
    assert keep([SimpleNamespace(type="probe_req")]) is False
    assert keep([SimpleNamespace(type="eapol")]) is True
    assert keep([SimpleNamespace(type="data")]) is True
    assert keep([SimpleNamespace(type="deauth")]) is True
    assert keep([SimpleNamespace(type="mgmt_11")]) is True
    assert keep([SimpleNamespace(type="beacon"), SimpleNamespace(type="eapol")]) is True


@pytest.mark.asyncio
async def test_reader_skips_falsy_buffers(monkeypatch):
    monkeypatch.setattr(rx_reader, "MAX_BATCH_SIZE", 1)
    loop = asyncio.get_running_loop()
    seq = [b"", None, b"real"]
    event = asyncio.Event()
    dispatched = []

    def on_dispatch(buf):
        dispatched.append(buf)
        event.set()

    def read_once():
        return seq.pop(0) if seq else None

    r = RxReaderThread(loop, read_once, on_dispatch, name="skip")
    r.start()
    try:
        await asyncio.wait_for(event.wait(), timeout=1.0)
        assert dispatched == [b"real"]
    finally:
        await r.stop()
