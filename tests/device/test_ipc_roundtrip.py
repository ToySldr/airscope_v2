"""The multi-core split is only viable if a parsed ``Packet`` survives the trip from a worker
process to the main process. These tests prove that with executable code: pickle round-trips
and a real ``multiprocessing.Queue`` hop in a spawned child. No hardware, no USB -- they run in
the normal mocked suite and guard the foundation the worker/proxy are built on.
"""
from __future__ import annotations

import multiprocessing as mp
import os
import pickle

import pytest

from airscope.device.mp import ipc
from airscope.dot11.packet import BeaconPacket, Packet


def _sample_packet() -> Packet:
    return Packet(
        type="data", type_id=2, subtype_id=0, bssid="78:67:0e:dd:fc:f2",
        source="b2:fe:ef:be:40:5a", dest="78:67:0e:dd:fc:f2", to_ds=True, from_ds=False,
        rssi=-66, raw=bytes(range(32)), ssid=None)


def _sample_beacon() -> BeaconPacket:
    return BeaconPacket(
        type="beacon", type_id=0, subtype_id=8, bssid="78:67:0e:dd:fc:f2",
        source="78:67:0e:dd:fc:f2", dest="ff:ff:ff:ff:ff:ff", to_ds=False, from_ds=False,
        rssi=-47, raw=bytes(range(48)), ssid="Verizon_B73NYW", channel=1,
        encryption="WPA2", akm_suites=[2], wps=True)


def test_packet_pickles_and_restores_identically():
    pkt = _sample_packet()
    back = pickle.loads(pickle.dumps(pkt))
    assert back == pkt
    assert back.transmitter == pkt.transmitter   # slotted-dataclass property survives


def test_beacon_subclass_pickles_with_its_extra_fields():
    beacon = _sample_beacon()
    back = pickle.loads(pickle.dumps(beacon))
    assert isinstance(back, BeaconPacket)
    assert back == beacon
    assert back.akm_suites == [2] and back.wps is True


@pytest.mark.parametrize("make", [_sample_packet, _sample_beacon])
def test_rxpacket_event_is_picklable(make):
    ev = ipc.RxPacket(pkt=make())
    back = pickle.loads(pickle.dumps(ev))
    assert back.pkt == make()


def test_every_command_and_event_is_picklable():
    msgs = [
        ipc.Connect(cid=1), ipc.SetChannel(cid=2, channel=6, scan=True), ipc.Close(cid=3),
        ipc.CheckTxCapability(cid=4), ipc.InjectFrame(cid=5, frame_bytes=b"\x00\x01"),
        ipc.InjectFrameSlowRetry(cid=6, frame_bytes=b"\xaa", retries=3, gap_s=0.1),
        ipc.EnableRxAcks(cid=7), ipc.DisableRxAcks(cid=8),
        ipc.EnterActiveMonitor(cid=9, mac=b"\x00" * 6, bssid=b"\x11" * 6),
        ipc.ExitActiveMonitor(cid=10), ipc.AcksSeen(cid=11, mac=b"\x22" * 6),
        ipc.Shutdown(cid=12),
        ipc.Reply(cid=1, ok=True, value=True), ipc.Reply(cid=2, ok=False, error="boom"),
        ipc.TxObserved(frame_bytes=b"\xde\xad"), ipc.DeviceLost(error="USBError(110)"),
        ipc.Progress(cid=1, percentage=50.0, message="bringing up"),
    ]
    for m in msgs:
        assert pickle.loads(pickle.dumps(m)) == m


def _echo_child(q_in: "mp.Queue", q_out: "mp.Queue") -> None:
    """Child process: receive a Packet off q_in, re-emit it inside an RxPacket on q_out --
    the exact traffic a worker produces."""
    pkt = q_in.get(timeout=10)
    q_out.put(ipc.RxPacket(pkt=pkt))


@pytest.mark.skipif(not hasattr(os, "fork"),
                    reason="fork needed to share this test module's target with the child; "
                           "the pickle tests above already prove spawn-grade serialization")
def test_packet_crosses_a_real_process_boundary():
    # 'fork' so the child inherits this already-imported test module (the real worker uses its
    # own importable entry point, so it will spawn). The serialization itself -- the actual
    # risk -- is covered cross-platform by the pickle tests above.
    ctx = mp.get_context("fork")
    q_in, q_out = ctx.Queue(), ctx.Queue()
    proc = ctx.Process(target=_echo_child, args=(q_in, q_out))
    proc.start()
    try:
        sent = _sample_beacon()
        q_in.put(sent)
        ev = q_out.get(timeout=15)
    finally:
        proc.join(timeout=15)
    assert isinstance(ev, ipc.RxPacket)
    assert ev.pkt == sent
    assert proc.exitcode == 0
