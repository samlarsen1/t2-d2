"""Loads the stocks, schedules and buying rules, and checks them before anything is traded.

They come from the private folder that ``T2_CONFIG_DIR`` names or, until that is set, from this
repository's ``config/``. Without either, the made-up examples are used, and no real order is
placed on them. ``t2config.py`` finds the folder.
"""
from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

import yaml
from t2d2_algo.engine import load_strategy_configs, parse_strategy_configs
from t2d2_algo.strategies.base import StrategyConfig

from scheduler.t2config import (
    SCHEDULES,
    SETTING,
    STOCKS,
    STRATEGY,
    ConfigFolder,
    ConfigFolderError,
    find_config,
)

# This app's own folder: the checkout that holds services/ and examples/.
APP_DIR = Path(__file__).resolve().parents[4]
NEEDS = (STOCKS, SCHEDULES, STRATEGY)
MARKETS = ("uk", "us", "europe")
ACTIONS = ("trade", "analyse", "report")

# Session names become systemd unit names, and schedules a line in a timer.
_SESSION = re.compile(r"[a-z0-9_]+")
_SCHEDULE = re.compile(r"[A-Za-z0-9*.,:/~ _+-]+")


class ConfigError(ValueError):
    """The configuration or environment is invalid. Exits with ``Exit.CONFIG``."""


@dataclass
class Configuration:
    """Everything the operator chooses, and where it came from.

    Attributes:
        stocks: Parsed ``stocks.yaml``.
        schedules: Parsed ``schedules.yaml``.
        strategies: Each buying mode, with the global limits.
        source: What the run report records.
        is_example: True for made-up stocks or rules, wherever they were read from. Never place a
            real order on them.
        notes: Anything the operator should be told.
    """

    stocks: dict[str, Any]
    schedules: dict[str, Any]
    strategies: dict[str, StrategyConfig]
    source: dict[str, object]
    is_example: bool = False
    notes: list[str] = field(default_factory=list)


# --- the rules in strategy.yaml ---------------------------------------------------------------


@dataclass(frozen=True)
class _Number:
    """A finite number within limits. ``whole`` allows only integers."""

    low: float = -math.inf
    high: float = math.inf
    whole: bool = False
    may_be_null: bool = False

    def problem(self, value: object) -> str | None:
        if value is None and self.may_be_null:
            return None
        kinds = int if self.whole else (int, float)
        if isinstance(value, bool) or not isinstance(value, kinds) or not math.isfinite(value):
            return "must be a whole number" if self.whole else "must be a number"
        if not self.low <= value <= self.high:
            return f"must be from {self.low:g} to {self.high:g}"
        return None


@dataclass(frozen=True)
class _Is:
    """A value of one type and, if ``among`` is given, one of those."""

    kind: type
    among: tuple[str, ...] = ()
    may_be_null: bool = False

    def problem(self, value: object) -> str | None:
        if value is None and self.may_be_null:
            return None
        if not isinstance(value, self.kind):
            return f"must be a {self.kind.__name__}"
        if self.among and value not in self.among:
            return f"must be one of {', '.join(self.among)}"
        return None


_Rules = dict[str, _Number | _Is]
_SHARE = _Number(0.01, 100)
_MONEY = _Number(0)
_COUNT = _Number(0, whole=True)
_DAYS = _Number(1, whole=True)
# A fall is written as a negative number. Without the sign, almost any day would count as one.
_FALL = _Number(-100, -0.01, may_be_null=True)

_MODE_REQUIRED: _Rules = {
    "max_position_increase_pct": _SHARE,
    "max_cash_deploy_pct": _SHARE,
    "max_portfolio_weight_pct": _SHARE,
    "order_type": _Is(str, ("limit", "market")),
    "limit_discount_pct": _Number(0, 99),
    "min_trade_gbp": _MONEY,
}
_MODE_OPTIONAL: _Rules = {
    "description": _Is(str),
    "trigger": _Is(str),
    "min_daily_dip_pct": _FALL,
    "min_weekly_dip_pct": _FALL,
    "require_both_timeframes": _Is(bool),
    "max_pct_above_52w_low": _Number(0, may_be_null=True),
    "min_quarter_change_pct": _FALL,
    "min_half_year_change_pct": _FALL,
    "trade_weekday": _Is(str, may_be_null=True),
    "trade_sessions": _Is(list, may_be_null=True),
    "require_rising_trend_sma": _Is(bool),
}
_LIMITS: _Rules = {
    "absolute_max_cash_deploy_pct": _SHARE,
    "min_cash_reserve_gbp": _MONEY,
    "min_trade_floor_gbp": _MONEY,
    "limit_order_expiry_days": _DAYS,
    "max_trades_per_run": _COUNT,
    "ticker_cooldown_hours": _COUNT,
}
_ANALYSIS_REQUIRED: _Rules = {
    "daily_lookback_days": _DAYS,
    "weekly_lookback_days": _DAYS,
    "rsi_max_buy": _Number(0, 100),
}
_ANALYSIS_OPTIONAL: _Rules = {
    "quarter_lookback_days": _DAYS,
    "half_year_lookback_days": _DAYS,
    "year_lookback_days": _DAYS,
    "trend_sma_days": _DAYS,
    "trend_slope_days": _DAYS,
}


def _check(raw: object, where: str, required: _Rules, optional: _Rules) -> list[str]:
    if not isinstance(raw, dict):
        return [f"{where}: is not a set of named settings"]
    known = required | optional
    problems = [f"{where}.{key}: is missing" for key in required if key not in raw]
    problems += [f"{where}.{key}: is not a setting" for key in raw if key not in known]
    for key, value in raw.items():
        if key in known and (problem := known[key].problem(value)):
            problems.append(f"{where}.{key}: {problem}")
    return problems


def _buy_section(raw: dict[str, Any]) -> dict[str, Any]:
    """The checked ``buy`` section of the combined ``strategy.yaml``."""
    if set(raw) != {"buy", "sell"}:
        raise ConfigError(f"{STRATEGY} must have the sections buy and sell, and no others")
    buy = raw["buy"]
    parts = {"modes", "global_limits", "analysis"}
    if not isinstance(buy, dict) or set(buy) != parts:
        raise ConfigError(f"{STRATEGY}: buy must have {', '.join(sorted(parts))}, and no others")
    modes = buy["modes"]
    if not isinstance(modes, dict) or not modes:
        raise ConfigError(f"{STRATEGY}: buy.modes has no modes")
    problems = [
        problem
        for name, mode in modes.items()
        for problem in _check(mode, f"buy.modes.{name}", _MODE_REQUIRED, _MODE_OPTIONAL)
    ]
    problems += _check(buy["global_limits"], "buy.global_limits", _LIMITS, {})
    problems += _check(buy["analysis"], "buy.analysis", _ANALYSIS_REQUIRED, _ANALYSIS_OPTIONAL)
    if problems:
        raise ConfigError(f"Invalid {STRATEGY}: " + "; ".join(problems))
    return buy


# --- stocks.yaml and schedules.yaml -------------------------------------------------------------


def _check_stocks(stocks: dict[str, Any]) -> None:
    markets = stocks.get("markets")
    if not isinstance(markets, dict) or not markets:
        raise ConfigError(f"Invalid {STOCKS}: it has no markets")
    problems = [f"unknown market {name!r}" for name in markets if name not in MARKETS]
    codes: Counter[str] = Counter()
    for market, settings in markets.items():
        tickers = settings.get("tickers") if isinstance(settings, dict) else None
        if not isinstance(tickers, list):
            problems.append(f"{market}: has no list of tickers")
            continue
        for ticker in tickers:
            if not isinstance(ticker, dict):
                problems.append(f"{market}: {ticker!r} is not a stock")
                continue
            for key in ("symbol", "t212_ticker"):
                if not isinstance(ticker.get(key), str) or not ticker[key]:
                    problems.append(f"{market}/{ticker.get('symbol', '?')}: needs a {key} as text")
            codes[str(ticker.get("t212_ticker"))] += 1
    # Listed twice, a stock would be considered, and could be bought, twice.
    problems += [f"{code}: listed more than once" for code, n in codes.items() if n > 1]
    if problems:
        raise ConfigError(f"Invalid {STOCKS}: " + "; ".join(problems))


def _is_date(value: object) -> bool:
    try:
        return isinstance(value, str) and date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def _check_schedules(schedules: dict[str, Any]) -> None:
    sessions = schedules.get("sessions")
    if not isinstance(sessions, dict) or not sessions:
        raise ConfigError(f"Invalid {SCHEDULES}: it has no sessions")
    problems: list[str] = []
    for name, session in sessions.items():
        if not isinstance(name, str) or not _SESSION.fullmatch(name):
            problems.append(f"{name}: use only a-z, 0-9 and _ in a session's name")
        if not isinstance(session, dict):
            problems.append(f"{name}: is not a set of named settings")
            continue
        schedule, markets = session.get("schedule"), session.get("markets")
        if not isinstance(schedule, str) or not _SCHEDULE.fullmatch(schedule):
            problems.append(f"{name}: schedule must be one line in systemd's OnCalendar format")
        if not isinstance(markets, list) or not markets or any(m not in MARKETS for m in markets):
            problems.append(f"{name}: markets must list any of {', '.join(MARKETS)}")
        if session.get("action") not in ACTIONS:
            problems.append(f"{name}: action must be one of {', '.join(ACTIONS)}")
        if not isinstance(session.get("enabled", True), bool):
            problems.append(f"{name}: enabled must be true or false")
        if not isinstance(session.get("strategies") or [], list):
            problems.append(f"{name}: strategies must be a list")
    blackouts = schedules.get("blackout_dates") or {}
    if not isinstance(blackouts, dict) or any(m not in MARKETS for m in blackouts):
        problems.append(f"blackout_dates must be listed under any of {', '.join(MARKETS)}")
    else:
        # Without quotes YAML makes it a date, which matches nothing, so the day would be traded.
        problems += [
            f"blackout_dates.{market}: {day} must be a date in quotes, as YYYY-MM-DD"
            for market, days in blackouts.items()
            for day in days or []
            if not _is_date(day)
        ]
    if problems:
        raise ConfigError(f"Invalid {SCHEDULES}: " + "; ".join(problems))


def validate_stock_strategies(stocks: dict[str, Any], strategies: set[str]) -> None:
    """Check every traded ticker in stocks.yaml names a known strategy.

    Args:
        stocks: Parsed stocks.yaml.
        strategies: Strategy mode names defined in strategy.yaml.

    Raises:
        ConfigError: If any ticker has no ``strategy`` or an unknown one.
    """
    problems: list[str] = []
    for market, market_cfg in stocks.get("markets", {}).items():
        for ticker_entry in market_cfg.get("tickers", []):
            strategy = ticker_entry.get("strategy")
            label = f"{market}/{ticker_entry.get('symbol', '?')}"
            if strategy is None:
                problems.append(f"{label}: missing 'strategy'")
            elif strategy not in strategies:
                problems.append(f"{label}: unknown strategy {strategy!r}")
    if problems:
        raise ConfigError(
            f"Invalid stocks.yaml (valid strategies: {', '.join(sorted(strategies))}): "
            + "; ".join(problems)
        )


def validate_strategy_sessions(
    strategy_configs: dict[str, StrategyConfig], sessions: set[str]
) -> None:
    """Check every strategy's ``trade_sessions`` names a session in schedules.yaml.

    Args:
        strategy_configs: Strategy modes from strategy.yaml.
        sessions: Session names defined in schedules.yaml.

    Raises:
        ConfigError: If any strategy names an unknown session.
    """
    problems = [
        f"{mode}: unknown session {name!r}"
        for mode, cfg in strategy_configs.items()
        for name in cfg.trade_sessions or []
        if name not in sessions
    ]
    if problems:
        raise ConfigError("Invalid strategy.yaml trade_sessions: " + "; ".join(problems))


def validate_session_strategies(
    sessions: dict[str, dict[str, Any]], strategies: set[str]
) -> None:
    """Check every session's optional ``strategies`` list names known strategy modes.

    Args:
        sessions: The ``sessions`` mapping from schedules.yaml.
        strategies: Strategy mode names defined in strategy.yaml.

    Raises:
        ConfigError: If any session names an unknown strategy.
    """
    problems = [
        f"{session}: unknown strategy {name!r}"
        for session, session_cfg in sessions.items()
        for name in session_cfg.get("strategies") or []
        if name not in strategies
    ]
    if problems:
        raise ConfigError("Invalid schedules.yaml strategies: " + "; ".join(problems))


# --- loading ------------------------------------------------------------------------------------


def _read(path: Path) -> dict[str, Any]:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"can't read {path} ({type(exc).__name__})") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path} is not valid YAML") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"{path} is not a set of named settings")
    return raw


def _strategies(folder: ConfigFolder) -> dict[str, StrategyConfig]:
    try:
        return parse_strategy_configs(_buy_section(_read(folder.file(STRATEGY))))
    except ConfigError:
        raise
    except ValueError as exc:
        raise ConfigError(f"Invalid {STRATEGY}: {exc}") from exc


def _codes(stocks: dict[str, Any]) -> set[str]:
    return {t["t212_ticker"] for market in stocks["markets"].values() for t in market["tickers"]}


def _uses_an_example(
    stocks: dict[str, Any], strategies: dict[str, StrategyConfig], app_dir: Path
) -> bool:
    """Whether the stocks or the rules are the example's, so a copy can't place an order either."""
    try:
        example = find_config(app_dir, None, NEEDS)
        example_stocks = _read(example.file(STOCKS))
        return strategies == _strategies(example) or _codes(stocks) == _codes(example_stocks)
    except (ConfigFolderError, ConfigError):
        return False


def load_configuration(setting: str | None, app_dir: Path = APP_DIR) -> Configuration:
    """Load and check the configuration.

    Args:
        setting: The value of ``T2_CONFIG_DIR``. If it is set and wrong, nothing else is tried.
        app_dir: This app's own folder.

    Raises:
        ConfigError: If a file is missing or invalid.
    """
    notes: list[str] = []
    own = app_dir / "config"
    is_example = False
    if not (setting or "").strip() and (own / STRATEGY).exists():
        stocks, schedules = _read(own / STOCKS), _read(own / SCHEDULES)
        try:
            strategies = load_strategy_configs(own)
        except KeyError as exc:
            raise ConfigError(f"Invalid {STRATEGY}: {exc.args[0]} is missing") from exc
        except (ValueError, yaml.YAMLError) as exc:
            raise ConfigError(f"Invalid {STRATEGY}: {exc}") from exc
        source: dict[str, object] = {"folder": own.name, "example": False, "commit": None}
    else:
        try:
            folder = find_config(app_dir, setting, NEEDS)
        except ConfigFolderError as exc:
            raise ConfigError(str(exc)) from exc
        stocks, schedules = _read(folder.file(STOCKS)), _read(folder.file(SCHEDULES))
        strategies = _strategies(folder)
        source, is_example = folder.summary(), folder.is_example
        if folder.unused:
            notes.append(f"{folder.unused} exists but isn't used; set {SETTING} to use it")

    _check_stocks(stocks)
    _check_schedules(schedules)
    validate_stock_strategies(stocks, set(strategies))
    validate_strategy_sessions(strategies, set(schedules["sessions"]))
    validate_session_strategies(schedules["sessions"], set(strategies))

    is_example = is_example or _uses_an_example(stocks, strategies, app_dir)
    source["example"] = is_example
    if is_example:
        notes.insert(0, "these are made-up example stocks or rules, so no real order can be placed")
    return Configuration(stocks, schedules, strategies, source, is_example, notes)
