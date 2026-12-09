# -*- coding: utf-8 -*-
"""Separate bundled read-only fixtures from mutable runtime data."""
from __future__ import annotations

import os
from pathlib import Path


APP_DIR = Path(__file__).resolve().parent
BUNDLED_DATA_DIR = APP_DIR / "data"


def runtime_data_dir() -> Path:
    configured = os.environ.get("ZHXB_RUNTIME_DATA_DIR", "").strip()
    directory = Path(configured).expanduser() if configured else BUNDLED_DATA_DIR
    directory = directory.resolve()
    directory.mkdir(parents=True, exist_ok=True)
    return directory


RUNTIME_DATA_DIR = runtime_data_dir()


def runtime_path(*parts: str) -> Path:
    path = RUNTIME_DATA_DIR.joinpath(*parts)
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def fixture_path(*parts: str) -> Path:
    """Prefer a verified runtime override, otherwise use the bundled fixture."""
    override = RUNTIME_DATA_DIR.joinpath(*parts)
    return override if override.exists() else BUNDLED_DATA_DIR.joinpath(*parts)
