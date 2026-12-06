"""Persistent user preferences: a flat TOML file in the OS config dir."""
from __future__ import annotations

import os
import tomllib
from pathlib import Path, PureWindowsPath

from platformdirs import user_config_dir

_PATH = Path(user_config_dir("airscope", appauthor=False)) / "config.toml"


class ConfigError(Exception):
    pass


class Config:
    theme: str = "airscope-noir"
    captures_dir: str = "captures"
    save_pcap: bool = True
    wordlist_path: str = ""  # airscope-global-dictionary-setting: blank = auto RockYou
    log_level: str = "info"
    scanner_sort: str = "signal"
    scanner_sort_reverse: bool = True
    scanner_sort_delay: float = 2.0
    wps_attempt_delay: float = 0.0  # pause (s) between WPS PIN tries; raise to dodge rate-locks
    ascii_bars: bool = False  # ASCII meter fallback for terminals lacking block glyphs
    silenced_bssids: list[str] = []

    @classmethod
    def is_silenced(cls, bssid: str) -> bool:
        return bssid.lower() in cls.silenced_bssids

    @classmethod
    def load(cls) -> None:
        try:
            data = tomllib.loads(_PATH.read_text("utf-8"))
        except FileNotFoundError:
            return
        except (OSError, tomllib.TOMLDecodeError) as e:
            raise ConfigError(f"Failed to load config at {_PATH}: {e}") from e
        captures_dir_raw = data.get("captures_dir", cls.captures_dir)
        # Resolve relative paths to absolute so airscope always finds its
        # capture directory regardless of the working directory it was
        # launched from.  This matters because pip reinstalls, cron jobs,
        # and systemd services all start with different cwds.
        #
        # Resolution order:
        #   1. If already absolute → use as-is.
        #   2. Try CWD-relative (backward compat for existing setups).
        #   3. Fall back to ~/Projects/wifi-collector/captures which is
        #      the convention shared with wifi_collector_v14.py, so both
        #      tools see the same captures without manual config edits.
        if os.path.isabs(captures_dir_raw) or PureWindowsPath(captures_dir_raw).is_absolute():
            cls.captures_dir = captures_dir_raw
        else:
            cwd_relative = Path.cwd() / captures_dir_raw
            project_default = Path.home() / "Projects" / "wifi-collector" / captures_dir_raw
            if cwd_relative.is_dir():
                cls.captures_dir = str(cwd_relative)
            elif project_default.parent.is_dir() or project_default.exists():
                cls.captures_dir = str(project_default)
            else:
                # Keep the raw relative path as a last resort; load_capture_index
                # will simply return {} and airscope shows "no captures".
                cls.captures_dir = captures_dir_raw
        cls.save_pcap = data.get("save_pcap", cls.save_pcap)
        cls.wordlist_path = str(data.get("wordlist_path", "") or "")
        cls.theme = data.get("theme", cls.theme)
        cls.log_level = data.get("log_level", cls.log_level)
        cls.scanner_sort = data.get("scanner_sort", cls.scanner_sort)
        cls.scanner_sort_reverse = data.get("scanner_sort_reverse", cls.scanner_sort_reverse)
        cls.ascii_bars = bool(data.get("ascii_bars", cls.ascii_bars))
        raw_delay = data.get("scanner_sort_delay", cls.scanner_sort_delay)
        try:
            cls.scanner_sort_delay = float(raw_delay)
        except (ValueError, TypeError):
            pass
        try:
            cls.wps_attempt_delay = max(0.0, float(data.get("wps_attempt_delay", cls.wps_attempt_delay)))
        except (ValueError, TypeError):
            pass
        raw = data.get("silenced_bssids", cls.silenced_bssids)
        cls.silenced_bssids = [str(x).lower() for x in raw] if isinstance(raw, list) else cls.silenced_bssids

    @classmethod
    def save(cls) -> None:
        text = (
            f"captures_dir = {_fmt(cls.captures_dir)}\n"
            f"save_pcap = {_fmt(cls.save_pcap)}\n"
            f"wordlist_path = {_fmt(cls.wordlist_path)}\n"
            f"theme = {_fmt(cls.theme)}\n"
            f"log_level = {_fmt(cls.log_level)}\n"
            f"scanner_sort = {_fmt(cls.scanner_sort)}\n"
            f"scanner_sort_reverse = {_fmt(cls.scanner_sort_reverse)}\n"
            f"scanner_sort_delay = {_fmt(cls.scanner_sort_delay)}\n"
            f"wps_attempt_delay = {_fmt(cls.wps_attempt_delay)}\n"
            f"ascii_bars = {_fmt(cls.ascii_bars)}\n"
            f"silenced_bssids = {_fmt(cls.silenced_bssids)}\n"
        )
        try:
            _PATH.parent.mkdir(parents=True, exist_ok=True)
            _PATH.write_text(text, encoding="utf-8")
        except OSError as e:
            raise ConfigError(f"Failed to save config at {_PATH}: {e}") from e


def _fmt(v: object) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, list):
        return "[" + ", ".join(_fmt(x) for x in v) + "]"
    s = str(v)
    if "'" not in s and "\n" not in s:
        return "'" + s + "'"
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'
