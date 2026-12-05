"""The EvilTwin start-gate's backend-aware block message (``_eviltwin_block_reason``).

A card that can't host the fake AP on the kernel-monitor backend but whose userspace
driver supports AP mode is told to relaunch with AIRSCOPE_CAPTURE=pyusb, rather than the
dead-end "none of your cards can" line that reads like a hardware limit."""
from types import SimpleNamespace

import airscope.device.manager as mgr
from airscope.ui.screens.focus_v2.screen import _eviltwin_block_reason


def _member(ap_mode=False, vid=0x0bda, pid=0x8813):
    return SimpleNamespace(supports_ap_mode=ap_mode, vid=vid, pid=pid)


def test_no_block_when_a_card_can_host():
    assert _eviltwin_block_reason([_member(ap_mode=True)]) is None
    # One capable card is enough even alongside incapable ones.
    assert _eviltwin_block_reason([_member(ap_mode=False), _member(ap_mode=True)]) is None


def test_kernel_backend_capable_card_gets_pyusb_nudge(monkeypatch):
    monkeypatch.setattr(mgr, "kernel_backend_selected", lambda vid, pid: True)
    monkeypatch.setattr(mgr, "userspace_supports_ap_mode", lambda vid, pid: True)
    reason = _eviltwin_block_reason([_member(ap_mode=False)])
    assert reason is not None
    assert "AIRSCOPE_CAPTURE=pyusb" in reason
    assert "kernel capture" in reason


def test_truly_incapable_cards_get_generic_message(monkeypatch):
    monkeypatch.setattr(mgr, "kernel_backend_selected", lambda vid, pid: False)
    monkeypatch.setattr(mgr, "userspace_supports_ap_mode", lambda vid, pid: False)
    reason = _eviltwin_block_reason([_member(ap_mode=False)])
    assert reason is not None
    assert "AIRSCOPE_CAPTURE=pyusb" not in reason
    assert "none of your cards" in reason


def test_already_on_pyusb_stays_generic(monkeypatch):
    # Card's userspace driver supports AP mode, but it is NOT on the kernel backend (e.g. the
    # operator is already on pyusb and arming still failed): don't point them at a backend
    # they're already using.
    monkeypatch.setattr(mgr, "kernel_backend_selected", lambda vid, pid: False)
    monkeypatch.setattr(mgr, "userspace_supports_ap_mode", lambda vid, pid: True)
    reason = _eviltwin_block_reason([_member(ap_mode=False)])
    assert reason is not None
    assert "AIRSCOPE_CAPTURE=pyusb" not in reason
