"""Persistent user settings for Metadata Clearer (``config.json`` next to this file)."""
from __future__ import annotations

import json
import os
import tempfile

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(PROJECT_DIR, "config.json")

DEFAULTS: dict = {
    "strip_ads": True,
    "reset_timestamps": False,
    "deep_clean_ai": True,
    "create_backup": False,
    "auto_close": True,
    "auto_close_delay_sec": 3,
    "max_workers": 0,  # 0 = auto
    "theme": "light",  # "light" (default) | "dark"
}

_CHOICES = {"theme": ("light", "dark")}

_INT_LIMITS = {
    "auto_close_delay_sec": (1, 60),
    "max_workers": (0, 64),
}


def _coerce(key: str, value, default):
    if isinstance(default, bool):
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return bool(value)
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on")
        return default
    if isinstance(default, int):
        try:
            iv = int(value)
        except (TypeError, ValueError):
            return default
        lo, hi = _INT_LIMITS.get(key, (iv, iv))
        return max(lo, min(hi, iv))
    if key in _CHOICES:
        v = str(value).strip().lower()
        return v if v in _CHOICES[key] else default
    return value


def load_config(path: str = CONFIG_PATH) -> dict:
    """Return settings merged over defaults. Never raises."""
    cfg = dict(DEFAULTS)
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            for key, default in DEFAULTS.items():
                if key in data:
                    cfg[key] = _coerce(key, data[key], default)
    except (OSError, ValueError):
        pass
    return cfg


def save_config(cfg: dict, path: str = CONFIG_PATH) -> None:
    """Atomically write settings (temp file in same folder + os.replace)."""
    clean = {k: _coerce(k, cfg.get(k, d), d) for k, d in DEFAULTS.items()}
    fd, tmp = tempfile.mkstemp(prefix=".config-", suffix=".tmp", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(clean, f, indent=2)
            f.write("\n")
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def make_clean_options(cfg: dict | None = None):
    """Build a ``cleaner.CleanOptions`` from settings."""
    from cleaner import CleanOptions

    cfg = cfg or load_config()
    return CleanOptions(
        strip_ads=bool(cfg["strip_ads"]),
        reset_timestamps=bool(cfg["reset_timestamps"]),
        deep_clean_ai=bool(cfg["deep_clean_ai"]),
        create_backup=bool(cfg["create_backup"]),
        max_workers=int(cfg["max_workers"]) or None,
    )
