"""The run report's record of each decision and trade."""
from __future__ import annotations

from scheduler.main import result_data
from t2d2_algo.engine import Placement, RunResult
from t2d2_algo.strategies.base import TradeDecision


def test_trades_carry_order_id_client_ref_and_outcome() -> None:
    trade = TradeDecision(
        ticker="NET", should_trade=True, trade_value_gbp=100.0, reason="dip",
        daily_change_pct=-3.0, weekly_change_pct=-6.0, rsi=30.0, current_price=200.0,
        limit_price=198.5, t212_ticker="NET_US_EQ", strategy="mild", quantity=0.6,
        order_id=4242, client_ref="a" * 32, placed_at="2026-12-21T15:00:00+00:00",
        placement=Placement.RECOVERED,
    )
    result = RunResult(session="us_morning", available_cash_gbp=500.0)
    result.decisions = [trade]
    result.executed_trades = [trade]

    [row] = result_data(result)["trades"]

    assert row["order_id"] == 4242
    assert row["client_ref"] == "a" * 32
    assert row["placed_at"] == "2026-12-21T15:00:00+00:00"
    assert row["placement"] == "recovered"
