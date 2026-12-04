"""The ASCII meter-bar fallback (Config.ascii_bars): a compatibility mode for
terminals/fonts that can't render Unicode block elements (e.g. some Windows
consoles). When on, every live meter must render with pure ASCII."""
import pytest

from airscope.persist.config import Config
from airscope.ui import bar_glyphs as bg
from airscope.ui.icons import signal_tier
from airscope.ui.signal_bar import render_signal_bar


@pytest.fixture(autouse=True)
def _restore_ascii_bars():
    original = Config.ascii_bars
    yield
    Config.ascii_bars = original


def test_default_is_unicode_block_glyphs():
    Config.ascii_bars = False
    assert bg.spark_ramp() == " ▁▂▃▄▅▆▇█"
    assert bg.eighths_ramp() == " ▏▎▍▌▋▊▉█"
    assert bg.fill_block() == "█"
    assert bg.track_block() == "█"
    assert bg.tiers() == ("▁", "▂", "▃", "▅", "▇")
    assert bg.ascii_mode() is False


def test_ascii_mode_glyphs_are_all_ascii():
    Config.ascii_bars = True
    assert bg.ascii_mode() is True
    for ramp in (bg.spark_ramp(), bg.eighths_ramp(), bg.fill_block(), bg.track_block()):
        assert ramp.isascii(), f"{ramp!r} is not ASCII"
    assert all(t.isascii() for t in bg.tiers())
    # Ramps keep their 9-level shape (index 0 blank) so the renderers index safely.
    assert len(bg.spark_ramp()) == 9 and bg.spark_ramp()[0] == " "
    assert len(bg.eighths_ramp()) == 9 and bg.eighths_ramp()[0] == " "


def test_fill_and_track_differ_in_ascii_so_meter_reads_without_colour():
    """A filled cell and the empty track must be distinct shapes, not only
    distinct colours, so the bar stays legible on a monochrome terminal."""
    Config.ascii_bars = True
    assert bg.fill_block() != bg.track_block()


@pytest.mark.parametrize("rate", [None, 0.0, 5.0, 9.77, 100.0])
def test_render_signal_bar_is_pure_ascii_when_enabled(rate):
    Config.ascii_bars = True
    assert render_signal_bar(rate, width=10).plain.isascii()


def test_render_signal_bar_uses_block_glyph_by_default():
    Config.ascii_bars = False
    assert "█" in render_signal_bar(9.77, width=10).plain


def test_signal_tier_is_ascii_when_enabled():
    Config.ascii_bars = True
    for dbm in (-90, -75, -65, -55, -40):
        assert signal_tier(dbm).isascii()


def test_signal_tier_ramps_low_to_high():
    """Weak signal → earliest tier glyph; strong → last. True in both modes."""
    for ascii_mode in (False, True):
        Config.ascii_bars = ascii_mode
        ramp = bg.tiers()
        assert signal_tier(-85) == ramp[0]   # < -80
        assert signal_tier(-40) == ramp[4]   # > -50
