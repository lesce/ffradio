"""Stations file loading.

The stations file is the same ``radios.json`` the old Ruby version used:
a flat JSON object mapping a display name to a stream URL.
"""

from __future__ import annotations

import json
import os

DEFAULT_FILE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "radios.json"
)


class ConfigError(Exception):
    pass


def load_radios(path: str | None = None) -> dict[str, str]:
    """Return ``{station name: url}`` from the given (or default) file."""
    path = path or DEFAULT_FILE
    if not os.path.isfile(path):
        raise ConfigError(f"stations file not found: {path}")
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{path}: invalid JSON: {exc}") from exc
    if not isinstance(data, dict) or not data:
        raise ConfigError(f"{path}: expected a non-empty JSON object of name -> url")
    radios: dict[str, str] = {}
    for name, url in data.items():
        if not isinstance(name, str) or not name.strip():
            raise ConfigError(f"{path}: station name must be a non-empty string")
        if not isinstance(url, str) or not url.strip():
            raise ConfigError(f"{path}: no URL for station {name!r}")
        radios[name.strip()] = url.strip()
    return radios
