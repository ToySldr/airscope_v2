"""End-to-end proof of the worker/proxy split without hardware: a real worker *process* runs a
fake driver, and ``RemoteDriverProxy`` in this process drives it over the two queues.

Covers the whole surface the UI relies on -- connect (with progress + mirrored MAC), the parsed-
frame stream, channel set, the ACK tally crossing the process boundary, a forwarded command error,
and device-loss firing the disconnect callback. USB is never touched.

``fork`` is used so the child inherits this module's ``FakeDriver`` (the real worker spawns its own
importable entry point); ``tests/device/test_ipc_roundtrip.py`` proves the serialization itself is
spawn-grade cross-platform.
"""
from __future__ import annotations

import asyncio
import multiprocessing as mp
import os
import time
from typing import Callable, Optional

import pytest

from airscope.chips.driver import Driver, FakeMacSupport
from airscope.device.mp.proxy import RemoteDriverProxy
from airscope.dot11.packet import BeaconPacket

pytestmark = pytest.mark.skipif(
    not hasattr(os, "fork"),
    reason="fork lets the worker child inherit this module's FakeDriver; "
           "test_ipc_roundtrip proves spawn-grade serialization cross-platform")

KNOWN_MAC = b"\x11\x22\x33\x44\x55\x66"


def _beacon(channel: int) -> BeaconPacket:
    return BeaconPacket(
        type="beacon", type_id=0, subtype_id=8, bssid="78:67:0e:dd:fc:f2",
        source="78:67:0e:dd:fc:f2", dest="ff:ff:ff:ff:ff:ff", to_ds=False, from_ds=False,
        rssi=-50, raw=bytes(24), ssid="FakeNet", channel=channel,
        encryption="WPA2", akm_suites=[2], wps=False)


def _frame_with_addr2(mac: bytes) -> bytes:
    """A frame whose Addr2 (bytes 10:16) is ``mac`` -- the source the recipient's ACK returns to."""
    return bytes(10) + mac + bytes(2)


class FakeDriver(Driver):
    """A hardware-free driver: emits a few beacons on connect, fakes a link-ACK on armed TX, and
    can simulate an unplug. Runs inside the worker process."""

    SUPPORTED_CHANNELS = [1, 6, 11]
    AP_MODE = True
    FAKE_MAC = FakeMacSupport.SPOOFABLE

    @classmethod
    def from_usb_device(cls, dev, id_entry) -> "FakeDriver":   # pragma: no cover - unused here
        return cls()

    def __init__(self) -> None:
        super().__init__()
        self.mac_address: Optional[str] = None
        self.is_warm = False
        self._rx: Optional[Callable] = None
        self._disc: Optional[Callable] = None
        self._channel: Optional[int] = None

    def register_rx_callback(self, cb: Callable) -> None:
        self._rx = cb

    def register_disconnect_callback(self, cb: Callable) -> None:
        self._disc = cb

    async def connect(self, progress_cb=None) -> bool:
        if progress_cb is not None:
            progress_cb(0.4, "bringing up fake")
            progress_cb(1.0, "fake ready")
        self.mac_address = "aa:bb:cc:dd:ee:ff"
        if self._rx is not None:
            for ch in self.SUPPORTED_CHANNELS:
                self._rx(_beacon(ch))
        return True

    async def set_channel(self, channel: int, scan: bool = False) -> bool:
        if channel == 0:                       # test hook: simulate an unplug shortly after replying
            asyncio.get_running_loop().call_later(0.05, self._disc)  # type: ignore[misc]
            return True
        self._channel = channel
        return True

    async def close(self) -> None:
        return None

    async def _inject_frame(self, frame_bytes: bytes) -> bool:
        if self._ack_detect_on:                # synthesize the recipient's ACK to our Addr2
            addr2 = bytes(frame_bytes[10:16])
            self.record_ack(bytes(4) + addr2)  # record_ack reads RA at frame[4:10]
        return True

    def _stamp_tx_seq(self, frame_bytes: bytes) -> bytes:
        return frame_bytes

    async def _enable_rx_acks(self) -> None:
        return None

    async def _disable_rx_acks(self) -> None:
        return None

    async def check_tx_capability(self) -> tuple[bool, str]:
        return True, "fake tx ok"


def make_fake_driver() -> FakeDriver:
    """Picklable zero-arg factory the worker calls inside the child."""
    return FakeDriver()


def _new_proxy() -> RemoteDriverProxy:
    return RemoteDriverProxy(FakeDriver, make_fake_driver, mp_context=mp.get_context("fork"))


async def _wait_until(pred: Callable[[], bool], timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("condition not met within timeout")


def test_proxy_mirrors_static_capability_flags():
    # No process involved: the flags are read from the driver class in this process, which is what
    # keeps EvilTwin's supports_ap_mode check working without IPC.
    proxy = _new_proxy()
    assert proxy.AP_MODE is True
    assert proxy.FAKE_MAC is FakeMacSupport.SPOOFABLE
    assert proxy.SUPPORTED_CHANNELS == [1, 6, 11]


def test_connect_rx_channel_and_ack_cross_the_process_boundary():
    async def scenario() -> None:
        proxy = _new_proxy()
        rx: list = []
        progress: list = []
        proxy.register_rx_callback(rx.append)
        try:
            ok = await proxy.connect(progress_cb=lambda p, m: progress.append((p, m)))
            assert ok is True
            assert proxy.mac_address == "aa:bb:cc:dd:ee:ff"   # mirrored from the worker
            assert progress and progress[-1] == (1.0, "fake ready")

            await _wait_until(lambda: len(rx) >= 3)
            assert {p.channel for p in rx} == {1, 6, 11}      # parsed in the worker, delivered here
            assert all(isinstance(p, BeaconPacket) for p in rx)

            assert await proxy.set_channel(6) is True
            assert await proxy.check_tx_capability() == (True, "fake tx ok")

            await proxy.enable_rx_acks()
            assert await proxy.inject_frame(_frame_with_addr2(KNOWN_MAC)) is True
            await _wait_until(lambda: proxy.acks_seen(KNOWN_MAC) >= 1)   # fed by AckObserved, no IPC
            assert proxy.acks_seen(b"\x00" * 6) == 0
        finally:
            await proxy.close()
        assert proxy._proc is not None and not proxy._proc.is_alive()

    asyncio.run(scenario())


def test_forwarded_command_error_reraises():
    async def scenario() -> None:
        proxy = _new_proxy()
        try:
            await proxy.connect()
            # FakeDriver does not implement active monitor -> base raises NotImplementedError in the
            # worker -> Reply(ok=False) -> the awaiting proxy call re-raises.
            with pytest.raises(RuntimeError):
                await proxy.enter_active_monitor(b"\x00" * 6)
        finally:
            await proxy.close()

    asyncio.run(scenario())


def test_device_loss_fires_the_disconnect_callback():
    async def scenario() -> None:
        proxy = _new_proxy()
        loop = asyncio.get_running_loop()
        lost = loop.create_future()
        proxy.register_disconnect_callback(
            lambda: lost.set_result(True) if not lost.done() else None)
        try:
            await proxy.connect()
            await proxy.set_channel(0)          # FakeDriver simulates an unplug just after replying
            await asyncio.wait_for(lost, timeout=10)
            assert lost.result() is True
        finally:
            await proxy.close()

    asyncio.run(scenario())
