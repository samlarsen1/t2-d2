"""Tests for scheduler CLI argument parsing."""
from __future__ import annotations

import pytest
from scheduler.main import parse_args


@pytest.mark.parametrize(
    ("env_value", "flags", "expected"),
    [
        (None, [], True),
        ("true", [], True),
        ("false", [], False),
        ("FALSE", [], False),
        ("true", ["--no-dry-run"], False),
        ("false", ["--dry-run"], True),
        (None, ["--no-dry-run"], False),
    ],
)
def test_dry_run_resolution(
    monkeypatch: pytest.MonkeyPatch, env_value: str | None, flags: list[str], expected: bool
) -> None:
    if env_value is None:
        monkeypatch.delenv("DRY_RUN", raising=False)
    else:
        monkeypatch.setenv("DRY_RUN", env_value)

    args = parse_args(["--session", "us_morning", *flags])

    assert args.session == "us_morning"
    assert args.dry_run is expected


def test_session_names_come_from_the_configuration() -> None:
    assert parse_args(["--session", "asia_morning"]).session == "asia_morning"


@pytest.mark.parametrize("argv", [[], ["--session", "us_morning", "--show-schedule"]])
def test_one_thing_to_do_is_required(argv: list[str]) -> None:
    with pytest.raises(SystemExit):
        parse_args(argv)
