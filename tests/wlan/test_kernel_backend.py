"""Kernel-monitor backend selection + wiring. The kernel backend is the DEFAULT for 0bda:8812 /
0bda:8813 (live-validated 2026-11-23: both captured through the app on the kernel backend, no USB
detach). These prove each adapter resolves to KernelMonitorDriver and skips the setup gate, and that
the original "owned by the kernel" rejection is now reachable only under AIRSCOPE_CAPTURE=pyusb.
Covers device/manager.py (kernel_backend_selected / driver_for / resolve_driver) and
setup/linux.py (requires_setup)."""
import pytest

import airscope.device.manager as mgr
from airscope.chips.kernel_capture import KernelMonitorDriver
from airscope.models.device_id import DeviceID

_8812 = (0x0bda, 0x8812)
_8813 = (0x0bda, 0x8813)


@pytest.fixture(autouse=True)
def _clear_capture_env(monkeypatch):
    monkeypatch.delenv("AIRSCOPE_CAPTURE", raising=False)


# --- selection ---------------------------------------------------------------
def test_kernel_backend_is_default():
    assert mgr.kernel_backend_selected(*_8812)
    assert mgr.kernel_backend_selected(*_8813)


def test_pyusb_env_opts_out(monkeypatch):
    monkeypatch.setenv("AIRSCOPE_CAPTURE", "pyusb")
    assert not mgr.kernel_backend_selected(*_8812)
    assert not mgr.kernel_backend_selected(*_8813)


def test_not_for_other_adapters():
    assert not mgr.kernel_backend_selected(0x2357, 0x0137)   # a MediaTek id, not ours


# --- per-card backend mapping (mixed backends in one launch) -----------------
def test_per_card_mapping_splits_backends(monkeypatch):
    # The headline capability: 8814AU on the kernel backend AND 8812AU on PyUSB, one launch.
    monkeypatch.setenv("AIRSCOPE_CAPTURE", "0bda:8813=kernel,0bda:8812=pyusb")
    assert mgr.kernel_backend_selected(*_8813)        # 1900 -> kernel
    assert not mgr.kernel_backend_selected(*_8812)    # 036ACH -> PyUSB (soft-AP)


def test_single_override_leaves_other_on_default(monkeypatch):
    # Only the 8812AU is pushed to PyUSB; the 8813AU has no entry -> per-adapter default (kernel).
    monkeypatch.setenv("AIRSCOPE_CAPTURE", "0bda:8812=pyusb")
    assert not mgr.kernel_backend_selected(*_8812)
    assert mgr.kernel_backend_selected(*_8813)


def test_bare_token_is_default_and_overrides_win(monkeypatch):
    # A bare token sets the pool default; a per-card entry overrides just that card.
    monkeypatch.setenv("AIRSCOPE_CAPTURE", "kernel,0bda:8812=pyusb")
    assert not mgr.kernel_backend_selected(*_8812)    # override
    assert mgr.kernel_backend_selected(*_8813)        # bare default


def test_mapping_accepts_0x_and_mixed_case(monkeypatch):
    monkeypatch.setenv("AIRSCOPE_CAPTURE", "0X0BDA:0X8813=PYUSB")
    assert not mgr.kernel_backend_selected(*_8813)
    assert mgr.kernel_backend_selected(*_8812)        # untouched -> default


def test_malformed_entries_fail_safe_to_default(monkeypatch):
    # A bad value and an unparseable id are both ignored -> per-adapter default stands.
    monkeypatch.setenv("AIRSCOPE_CAPTURE", "0bda:8812=bogus,notanid=kernel,  ")
    assert mgr.kernel_backend_selected(*_8812)
    assert mgr.kernel_backend_selected(*_8813)


def test_per_card_mapping_resolves_mixed_drivers(monkeypatch):
    # End-to-end payoff: driver_for picks a DIFFERENT driver per card under one env.
    monkeypatch.setenv("AIRSCOPE_CAPTURE", "0bda:8813=kernel,0bda:8812=pyusb")
    cls_1900, key_1900 = mgr.driver_for(*_8813)
    cls_036, _ = mgr.driver_for(*_8812)
    assert cls_1900 is KernelMonitorDriver and key_1900 == "kernel-monitor"
    assert cls_036 is not KernelMonitorDriver         # userspace PyUSB chip driver


# --- env parsing helpers -----------------------------------------------------
def test_parse_vidpid_forms():
    assert mgr._parse_vidpid("0bda:8813") == (0x0bda, 0x8813)
    assert mgr._parse_vidpid("0x0bda:0x8813") == (0x0bda, 0x8813)
    assert mgr._parse_vidpid("nope") is None
    assert mgr._parse_vidpid("zz:8813") is None


def test_parse_capture_env_shapes():
    assert mgr._parse_capture_env("") == (None, {})
    assert mgr._parse_capture_env("pyusb") == ("pyusb", {})
    glob, ov = mgr._parse_capture_env("kernel,0bda:8812=pyusb")
    assert glob == "kernel" and ov == {(0x0bda, 0x8812): "pyusb"}


# --- userspace AP-mode probe (feeds the EvilTwin backend nudge) --------------
def test_userspace_supports_ap_mode_for_realtek_cards():
    # Both validated Realtek cards host a software AP on the userspace backend, even though
    # the kernel-monitor driver they default to cannot -- this is what lets the EvilTwin gate
    # point the operator at AIRSCOPE_CAPTURE=pyusb instead of implying the hardware can't.
    assert mgr.userspace_supports_ap_mode(*_8812)
    assert mgr.userspace_supports_ap_mode(*_8813)


def test_userspace_supports_ap_mode_ignores_backend_env(monkeypatch):
    # It reads the chip driver's AP_MODE regardless of the capture backend in force.
    monkeypatch.setenv("AIRSCOPE_CAPTURE", "kernel")
    assert mgr.userspace_supports_ap_mode(*_8813)


def test_userspace_supports_ap_mode_false_for_unsupported_id():
    assert not mgr.userspace_supports_ap_mode(0x1234, 0x5678)


# --- driver resolution -------------------------------------------------------
def test_driver_for_default_is_kernel_backend():
    for vid, pid in (_8812, _8813):
        cls, key = mgr.driver_for(vid, pid)
        assert cls is KernelMonitorDriver and key == "kernel-monitor"


def test_resolve_driver_default_is_kernel_backend():
    cls, key = mgr.resolve_driver(0x0bda, 0x8813, dev=None)   # the kernel path ignores dev
    assert cls is KernelMonitorDriver and key == "kernel-monitor"


def test_pyusb_env_resolves_userspace_driver(monkeypatch):
    monkeypatch.setenv("AIRSCOPE_CAPTURE", "pyusb")
    cls, _ = mgr.driver_for(*_8812)
    assert cls is not KernelMonitorDriver   # falls back to the PyUSB chip registry


# --- the regression: "owned by the kernel" rejection, and its bypass ---------
def test_requires_setup_false_by_default_for_kernel_backend():
    # default is the kernel backend -> kernel ownership is CORRECT -> no setup, no rejection
    from airscope.setup.linux import SetupLinux
    setup = SetupLinux()
    assert setup.requires_setup(DeviceID(*_8812, "RTL8812AU", bus=3, address=2)) is False
    assert setup.requires_setup(DeviceID(*_8813, "RTL8814AU", bus=1, address=2)) is False


def test_requires_setup_rejection_path_only_under_pyusb(monkeypatch):
    # The ORIGINAL failure ("Selected adapter is owned by the kernel") is now reachable ONLY when the
    # operator explicitly opts out to the PyUSB backend, which needs the detach setup.
    monkeypatch.setenv("AIRSCOPE_CAPTURE", "pyusb")
    import airscope.setup.linux as lin
    from airscope.setup.linux import SetupLinux
    monkeypatch.setattr(lin, "kernel_driver_bound", lambda ids: True)
    assert SetupLinux().requires_setup(DeviceID(*_8812, "RTL8812AU", bus=3, address=2)) is True


# --- dual-adapter: independent receiver instances ----------------------------
def test_dual_adapter_independent_driver_instances(monkeypatch):
    import airscope.chips.kernel_capture as kc
    monkeypatch.setattr(kc, "netdev_for",
                        lambda bus, address, **k: {(1, 2): "wlanA", (3, 2): "wlanB"}.get((bus, address)))

    class _Dev:
        def __init__(self, bus, addr):
            self.bus, self.address = bus, addr

    d1 = KernelMonitorDriver.from_usb_device(_Dev(1, 2), DeviceID(*_8813, "RTL8814AU"))
    d2 = KernelMonitorDriver.from_usb_device(_Dev(3, 2), DeviceID(*_8812, "RTL8812AU"))
    # distinct instances, distinct netdevs, independent (unopened) sockets/readers
    assert d1 is not d2
    assert (d1._netdev, d2._netdev) == ("wlanA", "wlanB")
    assert d1._sock is None and d2._sock is None
    assert d1._reader is None and d2._reader is None
