"""A session says which stocks it couldn't consider for want of prices."""
from __future__ import annotations

from pathlib import Path

import pytest
from scheduler import main
from test_contract import only_report
from test_order_expiry import FakeCycleClient, FakeNotifier, notifier  # noqa: F401 - fixture


def configure(notifier: FakeNotifier, monkeypatch: pytest.MonkeyPatch, *symbols: str) -> None:  # noqa: F811
    tickers = [{"symbol": s, "t212_ticker": f"{s}l_EQ", "strategy": "mild"} for s in symbols]
    notifier.config.stocks = {"markets": {"uk": {"tickers": tickers}}}
    monkeypatch.setattr(FakeCycleClient, "pending_orders", [])


def test_stocks_without_prices_are_reported_and_the_run_is_still_ok(
    notifier: FakeNotifier,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    t2_contract_dirs: Path,
) -> None:
    configure(notifier, monkeypatch, "AAA", "BBB")  # the fake provider has no prices

    assert main.main(["--session", "eu_morning", "--no-dry-run"]) == 0

    report = only_report(t2_contract_dirs)
    assert report["status"] == "ok"
    assert report["result"]["unpriced"] == ["AAA", "BBB"]
    assert report["summary"].endswith(", 2 without usable prices")
    assert notifier.messages[-1] == (
        "⚠️ T2-D2: no usable prices for AAA, BBB, so not considered\nSession: eu_morning"
    )


def test_nothing_is_said_when_no_stock_is_left_out(
    notifier: FakeNotifier,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    t2_contract_dirs: Path,
) -> None:
    configure(notifier, monkeypatch)

    assert main.main(["--session", "eu_morning", "--no-dry-run"]) == 0

    report = only_report(t2_contract_dirs)
    assert report["result"]["unpriced"] == [] and "prices" not in report["summary"]
    assert not any("prices" in message for message in notifier.messages)
