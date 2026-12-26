"""A session reports the buys that Trading212 refuses."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from config_for_tests import make_config, use
from scheduler import main
from scheduler.telegram import format_not_placed_message
from t2d2_algo.engine import AlgoEngine
from t2d2_algo.strategies.base import TradeDecision
from t2d2_client.client import Trading212Error
from t2d2_client.models import Order
from test_contract import only_report
from test_order_expiry import FakeCycleClient, FakeNotifier, notifier  # noqa: F401 - fixture

SCHEDULES = {"sessions": {"eu_morning": {"markets": ["uk"], "enabled": True}}}
REFUSED = {"type": "/api-errors/insufficient-funds", "detail": "Account 123 has £5"}
PRECISION = {
    "type": "/api-errors/quantity-precision-mismatch",
    "detail": "invalid quantity precision 1",
}


def make_buy(symbol: str) -> TradeDecision:
    return TradeDecision(
        ticker=symbol, should_trade=True, trade_value_gbp=100.0, reason="dip",
        daily_change_pct=-3.0, weekly_change_pct=-6.0, rsi=30.0, current_price=81.0,
        limit_price=80.19, t212_ticker=f"{symbol}l_EQ", strategy="mild", quantity=123.4567,
        currency="GBp", min_trade_gbp=10.0,
    )


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, float]]:
    """Orders sent. AAA is always refused, BBB only for its precision, CCC never."""
    orders: list[tuple[str, float]] = []

    async def place(self: FakeCycleClient, **kwargs: Any) -> Order:
        orders.append((kwargs["ticker"], kwargs["quantity"]))
        if kwargs["ticker"] == "AAAl_EQ":
            raise Trading212Error(400, str(REFUSED), REFUSED)
        if kwargs["ticker"] == "BBBl_EQ" and kwargs["quantity"] == 123.4567:
            raise Trading212Error(400, str(PRECISION), PRECISION)
        return Order.model_validate({"id": 5, "ticker": kwargs["ticker"], "type": "LIMIT"})

    monkeypatch.setattr(FakeCycleClient, "pending_orders", [])
    monkeypatch.setattr(FakeCycleClient, "place_limit_order", place, raising=False)
    return orders


def rank(monkeypatch: pytest.MonkeyPatch, *symbols: str) -> None:
    buys = [make_buy(symbol) for symbol in symbols]
    monkeypatch.setattr(AlgoEngine, "rank_decisions", lambda self, decisions: buys)
    use(monkeypatch, make_config(schedules=SCHEDULES, stocks={"markets": {}}))


def test_refused_order_fails_the_run_and_replaces_no_trades(
    notifier: FakeNotifier,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    t2_contract_dirs: Path,
    sent: list[tuple[str, float]],
) -> None:
    rank(monkeypatch, "AAA")

    assert main.main(["--session", "eu_morning", "--no-dry-run"]) == 1

    report = only_report(t2_contract_dirs)
    assert report["status"] == "failed"
    assert report["errors"] == ["AAA: order not placed, Trading212 refused it (insufficient funds)"]
    assert report["result"]["trades"] == []
    assert notifier.messages == [
        "⚠️ T2-D2: 1 order not placed\n"
        "AAA (£100.00): Trading212 refused it (insufficient funds)\n"
        "Session: eu_morning"
    ]
    assert sent == [("AAAl_EQ", 123.4567)]


def test_refusal_does_not_stop_or_hide_the_other_trades(
    notifier: FakeNotifier,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    t2_contract_dirs: Path,
    sent: list[tuple[str, float]],
) -> None:
    rank(monkeypatch, "AAA", "CCC")

    assert main.main(["--session", "eu_morning", "--no-dry-run"]) == 1

    report = only_report(t2_contract_dirs)
    assert [t["ticker"] for t in report["result"]["trades"]] == ["CCC"]
    assert report["result"]["deployed_gbp"] == 100.0
    assert [m.splitlines()[0] for m in notifier.messages] == [
        "T2-D2 BUY CCC [mild]",
        "⚠️ T2-D2: 1 order not placed",
    ]


def test_order_placed_on_the_second_try_is_an_ordinary_trade(
    notifier: FakeNotifier,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    t2_contract_dirs: Path,
    sent: list[tuple[str, float]],
) -> None:
    rank(monkeypatch, "BBB")

    assert main.main(["--session", "eu_morning", "--no-dry-run"]) == 0

    report = only_report(t2_contract_dirs)
    [trade] = report["result"]["trades"]
    assert (trade["quantity"], trade["trade_value_gbp"]) == (123.4, 99.95)
    assert report["result"]["deployed_gbp"] == 99.95
    assert report["errors"] == []
    assert sent == [("BBBl_EQ", 123.4567), ("BBBl_EQ", 123.4)]
    assert [m.splitlines()[1] for m in notifier.messages] == ["£99.95 (123.4 shares)"]


def test_message_lists_every_order_not_placed() -> None:
    first, second = make_buy("AAA"), make_buy("BBB")
    first.failure, second.failure = "it couldn't be sent (ConnectError)", "too small"

    assert format_not_placed_message([first, second], "eu_morning").splitlines() == [
        "⚠️ T2-D2: 2 orders not placed",
        "AAA (£100.00): it couldn't be sent (ConnectError)",
        "BBB (£100.00): too small",
        "Session: eu_morning",
    ]
