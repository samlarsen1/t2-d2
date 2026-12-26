"""Configurations for tests, made from the example files and never from anyone's own."""
from __future__ import annotations

import copy
import dataclasses
import shutil
import tempfile
from functools import cache
from pathlib import Path
from typing import Any

import pytest
from scheduler import main
from scheduler.configuration import APP_DIR, Configuration, load_configuration


def clone(parent: Path) -> Path:
    """A clone of this repository with only its examples."""
    app = parent / "t2-d2"
    shutil.copytree(APP_DIR / "examples", app / "examples")
    return app


@cache
def _example() -> Configuration:
    with tempfile.TemporaryDirectory() as parent:
        return load_configuration(None, clone(Path(parent)))


def make_config(**changes: Any) -> Configuration:
    """The example configuration with some parts replaced, allowed to place (fake) orders."""
    settings = {"is_example": False, "notes": [], **changes}
    config = dataclasses.replace(copy.deepcopy(_example()), **settings)
    for strategy in config.strategies.values():
        strategy.min_cash_reserve_gbp = 100.0  # the pretend account holds £500
    return config


def use(monkeypatch: pytest.MonkeyPatch, config: Configuration) -> Configuration:
    """Make the scheduler load ``config``."""
    monkeypatch.setattr(main, "load_configuration", lambda setting: config)
    return config
