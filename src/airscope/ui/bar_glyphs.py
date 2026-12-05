"""Meter/bar glyphs with an ASCII-compatibility fallback (``Config.ascii_bars``).

The live meters are drawn from Unicode block elements (``█ ▏▎▍ ▁▂▃``). Terminals
or fonts that can't render those - notably some Windows consoles / PowerShell -
show the meters as tofu boxes. When ``Config.ascii_bars`` is on, every live meter
falls back to plain ASCII so it stays legible everywhere.

Glyphs are chosen *at render time* (each helper reads ``Config.ascii_bars`` on
call), so toggling the Preferences setting takes effect on the next repaint
without restarting. The ASCII sets are mono-safe: a filled cell (``#``) and the
unfilled track (``-``) differ by shape, not only colour.

Scope is the functional meters only (packet dashboard, signal bar, signal-tier
prefix). The decorative ANSI card/mascot art is unaffected.
"""
from __future__ import annotations

from airscope.persist.config import Config

# Vertical sparkline ramp (packet dashboard), 9 levels; index 0 is blank.
# ASCII: a deliberately *tight* density ramp -- 5 distinct glyphs across the 9
# levels, plateauing on '=' and capping at '#'. A steady rate then sits on one
# glyph (a flat bar) instead of jittering across many, and a saturated row reads
# as solid '#'s rather than a blob of '@'s (which looked like streaming text).
_SPARK_UNICODE = " ▁▂▃▄▅▆▇█"
_SPARK_ASCII = " .:-==###"

# Horizontal left-fractional eighths (signal-bar partial tip), 9 levels; index 0 blank.
_EIGHTHS_UNICODE = " ▏▎▍▌▋▊▉█"
_EIGHTHS_ASCII = " .:-==###"

# Coarse signal-tier prefix glyphs, low -> high (5 tiers).
_TIERS_UNICODE = ("▁", "▂", "▃", "▅", "▇")
_TIERS_ASCII = (".", ":", "-", "+", "#")


def ascii_mode() -> bool:
    """True when the ASCII meter fallback is enabled in Preferences."""
    return bool(Config.ascii_bars)


def spark_ramp() -> str:
    """9-char vertical ramp for sparkline meters (index 0 blank)."""
    return _SPARK_ASCII if Config.ascii_bars else _SPARK_UNICODE


def eighths_ramp() -> str:
    """9-char left-fractional ramp for a horizontal bar's partial tip."""
    return _EIGHTHS_ASCII if Config.ascii_bars else _EIGHTHS_UNICODE


def fill_block() -> str:
    """Solid cell for a filled bar segment."""
    return "#" if Config.ascii_bars else "█"


def track_block() -> str:
    """Cell for the unfilled track behind a bar."""
    return "-" if Config.ascii_bars else "█"


def tiers() -> tuple[str, str, str, str, str]:
    """Coarse signal-tier glyphs, low -> high."""
    return _TIERS_ASCII if Config.ascii_bars else _TIERS_UNICODE
