"""
T2-D2 Algorithm Engine.

Evaluates trend signals against strategy config to produce TradeDecisions,
then executes orders via the Trading212 client.
"""
from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import ROUND_DOWN, Decimal
from pathlib import Path
from typing import Any

import yaml
from t2d2_client import Position, Trading212Client
from t2d2_client.client import Trading212Error, placement_may_have_reached
from t2d2_client.models import Order, TimeValidity
from t2d2_market_data.analysis import TrendSignal

from .links import instrument_url
from .strategies.base import (
    TRIGGER_DAILY_DIP,
    TRIGGER_LONG_TERM_DOWNTREND,
    StrategyConfig,
    TradeDecision,
)

logger = logging.getLogger(__name__)

# Limit prices are sent to 2 decimal places in the quote currency (cents, pence)
LIMIT_PRICE_DECIMALS = 2
QUANTITY_DECIMALS = 4


def _round_down(value: float, decimals: int) -> float:
    """Round towards zero so a buy never exceeds its budget or target price."""
    step = Decimal(1).scaleb(-decimals)
    return float(Decimal(str(value)).quantize(step, rounding=ROUND_DOWN))


@dataclass
class RunResult:
    session: str
    available_cash_gbp: float
    decisions: list[TradeDecision] = field(default_factory=list)
    executed_trades: list[TradeDecision] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    dry_run: bool = False
    unpriced: list[str] = field(default_factory=list)  # Left out for want of usable prices

    @property
    def total_deployed_gbp(self) -> float:
        return sum(t.trade_value_gbp for t in self.executed_trades)

    def summary(self) -> str:
        lines = [
            f"=== T2-D2 Run: {self.session} ===",
            f"Available cash: £{self.available_cash_gbp:.2f}",
            f"Decisions evaluated: {len(self.decisions)}",
            f"Trades {'simulated' if self.dry_run else 'executed'}: {len(self.executed_trades)}",
            f"Capital deployed: £{self.total_deployed_gbp:.2f}",
        ]
        if self.unpriced:
            lines.append(f"No usable prices: {', '.join(self.unpriced)}")
        if self.executed_trades:
            lines.append("\nTrades:")
            for t in self.executed_trades:
                lines.append(f"  {t}")
                url = instrument_url(t.t212_ticker or t.ticker)
                if url:
                    lines.append(f"    {url}")
        if self.errors:
            lines.append("\nErrors:")
            for e in self.errors:
                lines.append(f"  ! {e}")
        return "\n".join(lines)


def load_strategy_configs(config_dir: Path) -> dict[str, StrategyConfig]:
    """Load every strategy mode defined in ``strategy.yaml``.

    Args:
        config_dir: Directory containing ``strategy.yaml``.

    Returns:
        Mapping of mode name (e.g. ``"mild"``) to its config. Global limits and
        analysis settings are shared, so they are identical in every entry.
    """
    strategy_path = config_dir / "strategy.yaml"
    with open(strategy_path) as f:
        return parse_strategy_configs(yaml.safe_load(f))


def parse_strategy_configs(raw: dict[str, Any]) -> dict[str, StrategyConfig]:
    """Turn parsed ``modes``, ``global_limits`` and ``analysis`` settings into configs.

    Args:
        raw: The three sections.

    Returns:
        Mapping of mode name to its config, as for ``load_strategy_configs``.
    """
    global_cfg = raw["global_limits"]
    analysis_cfg = raw["analysis"]

    return {
        mode: StrategyConfig(
            mode=mode,
            min_daily_dip_pct=mode_cfg.get("min_daily_dip_pct"),
            min_weekly_dip_pct=mode_cfg.get("min_weekly_dip_pct"),
            max_position_increase_pct=mode_cfg["max_position_increase_pct"],
            max_cash_deploy_pct=mode_cfg["max_cash_deploy_pct"],
            order_type=mode_cfg["order_type"],
            limit_discount_pct=mode_cfg["limit_discount_pct"],
            max_portfolio_weight_pct=mode_cfg["max_portfolio_weight_pct"],
            min_trade_gbp=mode_cfg["min_trade_gbp"],
            absolute_max_cash_deploy_pct=global_cfg["absolute_max_cash_deploy_pct"],
            min_cash_reserve_gbp=global_cfg["min_cash_reserve_gbp"],
            min_trade_floor_gbp=global_cfg["min_trade_floor_gbp"],
            limit_order_expiry_days=global_cfg["limit_order_expiry_days"],
            max_trades_per_run=global_cfg["max_trades_per_run"],
            ticker_cooldown_hours=global_cfg["ticker_cooldown_hours"],
            rsi_max_buy=analysis_cfg["rsi_max_buy"],
            daily_lookback_days=analysis_cfg["daily_lookback_days"],
            weekly_lookback_days=analysis_cfg["weekly_lookback_days"],
            require_both_timeframes=mode_cfg.get("require_both_timeframes", False),
            trigger=mode_cfg.get("trigger", TRIGGER_DAILY_DIP),
            max_pct_above_52w_low=mode_cfg.get("max_pct_above_52w_low"),
            min_quarter_change_pct=mode_cfg.get("min_quarter_change_pct"),
            min_half_year_change_pct=mode_cfg.get("min_half_year_change_pct"),
            trade_weekday=mode_cfg.get("trade_weekday"),
            trade_sessions=mode_cfg.get("trade_sessions"),
            quarter_lookback_days=analysis_cfg.get("quarter_lookback_days", 63),
            half_year_lookback_days=analysis_cfg.get("half_year_lookback_days", 126),
            year_lookback_days=analysis_cfg.get("year_lookback_days", 252),
            require_rising_trend_sma=mode_cfg.get("require_rising_trend_sma", True),
            trend_sma_days=analysis_cfg.get("trend_sma_days", 200),
            trend_slope_days=analysis_cfg.get("trend_slope_days", 20),
        )
        for mode, mode_cfg in raw["modes"].items()
    }


def _dip_blend(daily_change_pct: float, weekly_change_pct: float) -> float:
    """Weighted daily/weekly move used to rank dip buys (most negative = strongest)."""
    return daily_change_pct * 0.4 + weekly_change_pct * 0.6


class AlgoEngine:
    """Core decision-making engine."""

    def __init__(self, config: StrategyConfig) -> None:
        self.config = config

    def evaluate(
        self,
        signal: TrendSignal,
        position: Position | None,
        available_cash: float,
        total_portfolio_value: float,
        fx_rate: float | None,
        recently_traded: set[str] | None = None,
    ) -> TradeDecision:
        """
        Evaluate a single ticker's signal and decide whether to trade.

        Args:
            signal: Trend data for the ticker.
            position: Current held position (None if not held).
            available_cash: Free ISA cash in account currency.
            total_portfolio_value: Total invested + cash.
            fx_rate: Quote-currency units per one unit of account currency, e.g. 100
                for a GBp (pence) quote in a GBP account, or 1.34 for USD. None if
                unknown, in which case the ticker is skipped.
            recently_traded: Tickers still in their post-trade cooldown.
        """
        cfg = self.config
        ticker = signal.ticker

        max_cash_pct = cfg.max_cash_deploy_pct / 100

        def skip(reason: str) -> TradeDecision:
            return TradeDecision(
                ticker=ticker,
                should_trade=False,
                trade_value_gbp=0.0,
                reason=reason,
                daily_change_pct=signal.daily_change_pct,
                weekly_change_pct=signal.weekly_change_pct,
                rsi=signal.rsi,
                current_price=signal.latest_price,
                strategy=cfg.mode,
            )

        # --- Gate checks ---

        # 0. Ticker cooldown
        if recently_traded and ticker in recently_traded:
            return skip(f"Cooldown: traded within last {cfg.ticker_cooldown_hours}h")

        # 1–2. Trend trigger: daily/weekly dip, or a long-term slide
        if cfg.trigger == TRIGGER_LONG_TERM_DOWNTREND:
            trigger = self._long_term_trigger(signal)
            if trigger is None:
                return skip(self._long_term_miss(signal))
        else:
            dip_miss = self._daily_dip_miss(signal)
            if dip_miss is not None:
                return skip(dip_miss)
            trigger = None

        # 3. Long-term uptrend — the trend SMA must be rising (unless the mode opts out)
        if cfg.require_rising_trend_sma:
            trend_miss = self._trend_sma_miss(signal)
            if trend_miss is not None:
                return skip(trend_miss)

        # 4. RSI gate — don't buy if momentum isn't oversold yet
        if signal.rsi > cfg.rsi_max_buy:
            return skip(f"RSI {signal.rsi:.1f} above max {cfg.rsi_max_buy}")

        # 5. Cash reserve check
        if available_cash <= cfg.min_cash_reserve_gbp:
            return skip(
                f"Insufficient cash "
                f"(£{available_cash:.2f} ≤ reserve £{cfg.min_cash_reserve_gbp:.2f})"
            )

        # 6. Portfolio weight — don't add to a stock that is already at its limit
        position_value = float(position.market_value) if position is not None else 0.0
        weight_limit = total_portfolio_value * (cfg.max_portfolio_weight_pct / 100)
        weight_room = weight_limit - position_value
        if weight_room <= 0:
            return skip(f"Holding at or above its {cfg.max_portfolio_weight_pct:g}% limit")

        # --- Size the trade ---

        # Base: % of available cash
        cash_budget = available_cash * max_cash_pct

        # If we hold a position, also cap by max_position_increase_pct
        if position is not None:
            max_from_position = position_value * (cfg.max_position_increase_pct / 100)
            trade_value = min(cash_budget, max_from_position)
        else:
            trade_value = cash_budget

        # Raise small percentage-based sizes to the fixed floor
        trade_value = max(trade_value, cfg.min_trade_floor_gbp)

        # Ensure we don't exceed available cash (less reserve)
        trade_value = min(trade_value, available_cash - cfg.min_cash_reserve_gbp)

        # Minimum trade size check
        min_trade = max(cfg.min_trade_gbp, cfg.min_trade_floor_gbp)
        if weight_room < min_trade:
            return skip(
                f"Holding only £{weight_room:.2f} below its "
                f"{cfg.max_portfolio_weight_pct:g}% portfolio limit"
            )
        trade_value = min(trade_value, weight_room)
        if trade_value < min_trade:
            return skip(f"Trade size £{trade_value:.2f} below minimum £{min_trade:.2f}")

        if fx_rate is None:
            return skip(f"No FX rate for quote currency {signal.currency or 'unknown'}")

        # --- Compute limit price if applicable (in the quote currency) ---
        limit_price: float | None = None
        if cfg.order_type == "limit":
            limit_price = _round_down(
                signal.latest_price * (1 - cfg.limit_discount_pct / 100), LIMIT_PRICE_DECIMALS
            )
            if limit_price <= 0:
                return skip(f"Limit price {limit_price} too small to place")

        # --- Convert the account-currency budget into a share count ---
        order_price = limit_price if limit_price is not None else signal.latest_price
        quantity = _round_down(trade_value * fx_rate / order_price, QUANTITY_DECIMALS)
        if quantity <= 0:
            return skip(f"Trade size £{trade_value:.2f} buys less than one share fraction")

        reason = (
            (f"{trigger}, " if trigger else "")
            + f"Daily: {signal.daily_change_pct:+.2f}%, "
            f"Weekly: {signal.weekly_change_pct:+.2f}%, "
            f"RSI: {signal.rsi:.1f}"
        )

        return TradeDecision(
            ticker=ticker,
            should_trade=True,
            trade_value_gbp=round(trade_value, 2),
            reason=reason,
            daily_change_pct=signal.daily_change_pct,
            weekly_change_pct=signal.weekly_change_pct,
            rsi=signal.rsi,
            current_price=signal.latest_price,
            limit_price=limit_price,
            strategy=cfg.mode,
            quantity=quantity,
            currency=signal.currency,
            min_trade_gbp=cfg.min_trade_gbp,
            downtrend_score=self._downtrend_score(signal),
        )

    def _downtrend_score(self, signal: TrendSignal) -> float:
        """Score how far ``signal`` has fallen, for ranking buys; more negative ranks first.

        Dip modes use the daily/weekly blend. Long-term modes use the deepest of that blend
        and the quarter and half-year falls, so a stock in a long slide isn't pushed down
        the ranking because it happens to be up on the day.
        """
        score = _dip_blend(signal.daily_change_pct, signal.weekly_change_pct)
        if self.config.trigger == TRIGGER_LONG_TERM_DOWNTREND:
            longer = [
                c
                for c in (signal.quarter_change_pct, signal.half_year_change_pct)
                if c is not None
            ]
            score = min([score, *longer])
        return score

    def _daily_dip_miss(self, signal: TrendSignal) -> str | None:
        """Return why the daily/weekly dip gates reject ``signal``, or None if it passes."""
        cfg = self.config
        min_daily = cfg.min_daily_dip_pct
        if min_daily is not None and signal.daily_change_pct > min_daily:
            return f"Daily change {signal.daily_change_pct:+.2f}% above threshold {min_daily:+.2f}%"
        if (
            cfg.require_both_timeframes
            and cfg.min_weekly_dip_pct is not None
            and signal.weekly_change_pct > cfg.min_weekly_dip_pct
        ):
            return (
                f"Weekly change {signal.weekly_change_pct:+.2f}% "
                f"above threshold {cfg.min_weekly_dip_pct:+.2f}%"
            )
        return None

    def _trend_sma_miss(self, signal: TrendSignal) -> str | None:
        """Return why the rising-trend-SMA gate rejects ``signal``, or None if it passes."""
        cfg = self.config
        label = f"SMA{cfg.trend_sma_days}"
        if signal.sma_trend is None or signal.sma_trend_prior is None:
            return (
                f"{label} slope unknown: needs {cfg.trend_history_days} days of prices"
            )
        if not signal.is_sma_trend_rising:
            return (
                f"{label} not rising: {signal.sma_trend:.4f} vs "
                f"{signal.sma_trend_prior:.4f} {cfg.trend_slope_days} days ago"
            )
        return None

    def _long_term_trigger(self, signal: TrendSignal) -> str | None:
        """Describe the long-term downtrend ``signal`` is in, or None if it isn't in one.

        A quarter or half-year fall only counts while the price is still below its 50-day
        SMA, so a stock that has already rebounded isn't bought on an old slide.
        """
        cfg = self.config
        if (
            cfg.max_pct_above_52w_low is not None
            and signal.pct_above_52w_low is not None
            and signal.pct_above_52w_low <= cfg.max_pct_above_52w_low
        ):
            return f"Near 52w low ({signal.pct_above_52w_low:+.2f}% above)"
        if not signal.is_below_sma50:
            return None
        if (
            cfg.min_half_year_change_pct is not None
            and signal.half_year_change_pct is not None
            and signal.half_year_change_pct <= cfg.min_half_year_change_pct
        ):
            return f"Half-year downtrend ({signal.half_year_change_pct:+.2f}%)"
        if (
            cfg.min_quarter_change_pct is not None
            and signal.quarter_change_pct is not None
            and signal.quarter_change_pct <= cfg.min_quarter_change_pct
        ):
            return f"Quarter downtrend ({signal.quarter_change_pct:+.2f}%)"
        return None

    @staticmethod
    def _long_term_miss(signal: TrendSignal) -> str:
        """Summarise the long-term signals for a ticker that isn't in a downtrend."""

        def pct(value: float | None) -> str:
            return "n/a" if value is None else f"{value:+.2f}%"

        return (
            f"No long-term downtrend: {pct(signal.pct_above_52w_low)} above 52w low, "
            f"quarter {pct(signal.quarter_change_pct)}, "
            f"half-year {pct(signal.half_year_change_pct)}, "
            f"{'below' if signal.is_below_sma50 else 'above'} SMA50"
        )

    def rank_decisions(self, decisions: list[TradeDecision]) -> list[TradeDecision]:
        """
        Rank trade decisions by downtrend strength — biggest fall first.
        Only returns decisions where should_trade is True. Long-term modes rank on their
        quarter/half-year fall too (see ``_downtrend_score``).
        """
        tradeable = [d for d in decisions if d.should_trade]
        # Most negative first; decisions without a score use the daily/weekly blend
        tradeable.sort(
            key=lambda d: (
                d.downtrend_score
                if d.downtrend_score is not None
                else _dip_blend(d.daily_change_pct, d.weekly_change_pct)
            )
        )
        return tradeable[: self.config.max_trades_per_run]

    def preserves_cash_reserve(self, decision: TradeDecision, available_cash: float) -> bool:
        """
        Check a decision against the cash left after earlier trades in the same run.

        Decisions are sized independently against the cash at the start of the run, so
        together they can use more than each one allows for on its own.
        """
        return available_cash - decision.trade_value_gbp >= self.config.min_cash_reserve_gbp


class Placement:
    """What happened to an order the executor tried to place."""

    PLACED = "placed"  # Trading212 accepted it and returned its id
    RECOVERED = "recovered"  # the response was lost, but the order was found afterwards
    UNKNOWN = "unknown"  # the response was lost and no order was found: it may exist
    FAILED = "failed"  # Trading212 refused it, or it was never sent
    DRY_RUN = "dry_run"


class TradeExecutor:
    """Executes ranked decisions against the Trading212 API."""

    def __init__(self, client: Trading212Client, dry_run: bool = False) -> None:
        self.client = client
        self.dry_run = dry_run

    async def execute(self, decision: TradeDecision) -> bool:
        """Place the decision's order, recording its client ref, time, outcome and order id.

        An order refused for having too many decimals is sent once more, rounded down to what
        the instrument accepts. Nothing else is sent again.

        Returns:
            True if the order was placed, or may have been (so the caller counts the cash as
            spent); False if Trading212 refused it.
        """
        decision.client_ref = uuid.uuid4().hex
        if self.dry_run:
            decision.placement = Placement.DRY_RUN
            logger.info("[DRY RUN] Would execute: %s (ref %s)", decision, decision.client_ref)
            return True

        try:
            order = await self._send(decision)
        except Exception as e:
            if not self._shrink(decision, e):
                return await self._not_confirmed(decision, e)
            logger.warning(
                "Quantity of %s (ref %s) had too many decimals; sending %s instead",
                decision.ticker, decision.client_ref, decision.quantity,
            )
            try:
                order = await self._send(decision)
            except Exception as again:
                return await self._not_confirmed(decision, again)

        decision.order_id = order.id
        decision.placement = Placement.PLACED
        logger.info("Executed: %s (order %s, ref %s)", decision, order.id, decision.client_ref)
        return True

    async def _send(self, decision: TradeDecision) -> Order:
        """Send the decision's order once, recording when."""
        ticker = decision.t212_ticker or decision.ticker
        decision.placed_at = datetime.now(UTC).isoformat()
        # Limit price is only set for decisions from limit-order strategies
        if decision.limit_price is not None:
            return await self.client.place_limit_order(
                ticker=ticker,
                quantity=decision.quantity,
                limit_price=decision.limit_price,
                time_validity=TimeValidity.GTC,
            )
        return await self.client.place_market_order(ticker=ticker, quantity=decision.quantity)

    @staticmethod
    def _shrink(decision: TradeDecision, error: Exception) -> bool:
        """Round the quantity down to the decimals a refusal allows. False if it can't be resent.

        The value is checked against the strategy's own minimum. ``min_trade_floor_gbp`` is what
        small trades are raised to, so a trade of that size would always end up just below it.
        """
        decimals = error.quantity_decimals if isinstance(error, Trading212Error) else None
        if decimals is None:
            return False
        quantity = _round_down(decision.quantity, decimals)
        if quantity >= decision.quantity:
            return False  # the quantity already fitted, so rounding isn't the answer
        value = round(decision.trade_value_gbp * quantity / decision.quantity, 2)
        if quantity <= 0 or value < decision.min_trade_gbp:
            decision.failure = f"too small once rounded down to {decimals} decimals"
            return False
        # Whole shares go out as "12": in "12.0" the zero could count as a decimal
        decision.quantity = quantity if decimals else int(quantity)
        decision.trade_value_gbp = value
        return True

    async def _not_confirmed(self, decision: TradeDecision, error: Exception) -> bool:
        """Record an order that wasn't confirmed. True if it may exist all the same."""
        if not placement_may_have_reached(error):
            decision.placement = Placement.FAILED
            if decision.failure is None:
                decision.failure = (
                    f"Trading212 refused it ({error.reason})"
                    if isinstance(error, Trading212Error)
                    else f"it couldn't be sent ({type(error).__name__})"
                )
            logger.error(
                "Failed to execute %s (ref %s): %s", decision.ticker, decision.client_ref, error
            )
            return False
        logger.warning(
            "No clear answer placing %s (ref %s): %s; looking for the order",
            decision.ticker, decision.client_ref, type(error).__name__,
        )
        await self._recover(decision)
        return True

    async def _recover(self, decision: TradeDecision) -> None:
        """Look for an order whose placement response was lost, and record what was found."""
        sent_at = datetime.fromisoformat(str(decision.placed_at))  # set by _send
        try:
            order_id = await self.client.find_order(
                ticker=decision.t212_ticker or decision.ticker,
                quantity=decision.quantity,
                limit_price=decision.limit_price,
                since=sent_at,
            )
        except Exception as e:
            logger.error(
                "Could not look for order %s (ref %s): %s",
                decision.ticker, decision.client_ref, type(e).__name__,
            )
            order_id = None
        decision.order_id = order_id
        decision.placement = Placement.RECOVERED if order_id is not None else Placement.UNKNOWN
        if order_id is None:
            logger.error(
                "Order for %s (ref %s) may have been placed; no matching order found",
                decision.ticker, decision.client_ref,
            )
        else:
            logger.info(
                "Found order %s for %s (ref %s)", order_id, decision.ticker, decision.client_ref
            )
