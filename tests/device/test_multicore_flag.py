"""The multi-core opt-in is off unless explicitly enabled, and the kernel-monitor backend is
excluded from it. These guard the gate itself; the worker/proxy behaviour is covered by
test_mp_proxy and the real USB path is Kali-only."""
from __future__ import annotations

import pytest

from airscope.device import manager


def test_multicore_disabled_by_default(monkeypatch):
    monkeypatch.delenv("AIRSCOPE_MULTICORE", raising=False)
    assert manager.multicore_enabled() is False


@pytest.mark.parametrize("value,expected", [
    ("1", True), ("true", True), ("TRUE", True), ("yes", True), ("on", True),
    ("0", False), ("false", False), ("", False), ("off", False), ("maybe", False),
])
def test_multicore_env_parsing(monkeypatch, value, expected):
    monkeypatch.setenv("AIRSCOPE_MULTICORE", value)
    assert manager.multicore_enabled() is expected
