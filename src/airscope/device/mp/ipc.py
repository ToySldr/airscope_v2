"""The wire protocol between the main process and a per-adapter worker process.

Two directions:

* **Commands** (main -> worker): one dataclass per proxied ``Driver`` call, each carrying a
  monotonically increasing ``cid`` so the proxy can match the worker's ``Reply`` to the right
  awaiting caller. ``Shutdown`` ends the worker loop.
* **Events** (worker -> main): an asynchronous stream the proxy pumps on a reader thread --
  ``RxPacket`` (the hot path: one parsed frame), ``TxObserved``, ``DeviceLost``, ``Progress``
  (connect progress), and ``Reply`` (the result of a Command).

Everything here must be picklable: these objects travel through a ``multiprocessing.Queue``.
They are plain ``@dataclass(frozen=True)`` holding only str/int/bool/bytes/None and (for
``RxPacket``) a ``dot11.packet.Packet``, which is itself a pure-data slotted dataclass. No
locks, device handles or callables ever cross the boundary -- the worker re-opens its card by
(vid, pid, bus, address) and connect-progress callbacks are rebuilt on the main side from the
``Progress`` stream.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Union

from airscope.dot11.packet import Packet

# ---------------------------------------------------------------------------
# Commands: main -> worker. Each carries a correlation id (cid); the worker
# answers with a Reply carrying the same cid. One dataclass per Driver method.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Connect:
    cid: int


@dataclass(frozen=True)
class SetChannel:
    cid: int
    channel: int
    scan: bool = False


@dataclass(frozen=True)
class Close:
    cid: int


@dataclass(frozen=True)
class CheckTxCapability:
    cid: int


@dataclass(frozen=True)
class InjectFrame:
    cid: int
    frame_bytes: bytes


@dataclass(frozen=True)
class InjectFrameSlowRetry:
    """Runs the whole ACK-watched resend loop inside the worker (one IPC hop, not one per
    resend), so the tight RX-tap round-trip stays next to the card. Mirrors the base
    ``Driver.inject_frame_slow_retry(frame_bytes, timeout, max_resends)``."""
    cid: int
    frame_bytes: bytes
    timeout: Optional[float] = None
    max_resends: int = 0


@dataclass(frozen=True)
class EnableRxAcks:
    cid: int


@dataclass(frozen=True)
class DisableRxAcks:
    cid: int


@dataclass(frozen=True)
class EnterActiveMonitor:
    cid: int
    mac: bytes
    bssid: Optional[bytes] = None


@dataclass(frozen=True)
class ExitActiveMonitor:
    cid: int


@dataclass(frozen=True)
class Shutdown:
    """Terminate the worker loop. No reply; the worker closes the card and exits."""
    cid: int


Command = Union[
    Connect, SetChannel, Close, CheckTxCapability, InjectFrame, InjectFrameSlowRetry,
    EnableRxAcks, DisableRxAcks, EnterActiveMonitor, ExitActiveMonitor, Shutdown,
]

# ---------------------------------------------------------------------------
# Events: worker -> main. Replies to commands + the async RX/TX/lifecycle stream.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Reply:
    """Result of the command with this cid. ``ok`` false => ``error`` holds a repr; the proxy
    re-raises it as a RuntimeError so the awaiting caller fails as it would in-process."""
    cid: int
    ok: bool
    value: object = None
    error: Optional[str] = None


@dataclass(frozen=True)
class RxPacket:
    """One parsed frame off this card. The hot path -- the whole point of the worker is that
    the parse that produced ``pkt`` ran on the worker's core, not the main loop's."""
    pkt: Packet


@dataclass(frozen=True)
class AckObserved:
    """The worker's driver tallied a link-ACK to ``mac`` (an armed TX source). The proxy keeps a
    local per-mac counter from this stream so the synchronous ``acks_seen()`` the WPS campaign
    polls never has to block on a cross-process round-trip. Reset when RX-acks are re-armed."""
    mac: bytes


@dataclass(frozen=True)
class DeviceLost:
    """The worker lost its adapter (USB error / unplug). ``error`` is the exception repr."""
    error: str


@dataclass(frozen=True)
class Progress:
    """Connect bring-up progress, replayed into the caller's progress_cb on the main side."""
    cid: int
    percentage: float
    message: str


Event = Union[Reply, RxPacket, AckObserved, DeviceLost, Progress]
