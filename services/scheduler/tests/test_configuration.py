"""Where the configuration comes from, what is refused, and that examples never trade."""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from datetime import date
from pathlib import Path
from typing import Any

import pytest
import yaml
from config_for_tests import clone, make_config, use
from scheduler import main
from scheduler.configuration import APP_DIR, ConfigError, load_configuration
from t2d2_algo.engine import AlgoEngine
from test_not_placed import make_buy
from test_order_expiry import FakeCycleClient, FakeNotifier, notifier  # noqa: F401 - fixture

FILES = ("stocks", "schedules", "strategy")


@pytest.fixture
def app(tmp_path: Path) -> Path:
    """A clone with only its examples, beside a t2-config with other stocks and rules."""
    app = clone(tmp_path)
    folder = tmp_path / "t2-config"
    folder.mkdir()
    for name in FILES:
        shutil.copy(app / "examples" / f"{name}.example.yaml", folder / f"{name}.yaml")
    edit(folder / "stocks.yaml", "KO_US_EQ", "PEP_US_EQ")
    edit(folder / "strategy.yaml", "min_daily_dip_pct: -5.0", "min_daily_dip_pct: -4.5")
    return app


def edit(path: Path, old: str, new: str) -> None:
    text = path.read_text("utf-8")
    assert old in text
    path.write_text(text.replace(old, new, 1), "utf-8")


def give_own_config(app: Path) -> None:
    """The files in this repository's own config folder, in their format from before t2-config."""
    (app / "config").mkdir()
    mine = app.parent / "t2-config"
    for name in ("stocks", "schedules"):
        shutil.copy(mine / f"{name}.yaml", app / "config" / f"{name}.yaml")
    buy = yaml.safe_load((mine / "strategy.yaml").read_text("utf-8"))["buy"]
    buy["modes"]["mild"]["min_daily_dip_pct"] = -9.0
    (app / "config" / "strategy.yaml").write_text(yaml.safe_dump(buy))


def test_the_private_folder_wins_over_this_repositorys_files(app: Path) -> None:
    give_own_config(app)
    config = load_configuration("../t2-config", app)
    assert config.strategies["mild"].min_daily_dip_pct == -4.5
    assert config.source == {"folder": "t2-config", "example": False, "commit": None}
    assert not config.is_example and config.notes == []


def test_this_repositorys_files_are_used_until_the_folder_is_set(app: Path) -> None:
    give_own_config(app)
    config = load_configuration(None, app)
    assert config.strategies["mild"].min_daily_dip_pct == -9.0
    assert config.source["folder"] == "config" and not config.is_example


def test_without_either_the_examples_are_used_and_say_so(app: Path) -> None:
    config = load_configuration("", app)
    assert config.is_example and config.source["example"] is True
    assert "no real order" in config.notes[0]
    assert "t2-config exists but isn't used" in config.notes[1]


def test_a_wrong_folder_stops_and_never_falls_back(app: Path) -> None:
    give_own_config(app)
    with pytest.raises(ConfigError, match="t2-confg"):
        load_configuration("../t2-confg", app)


@pytest.mark.parametrize("copied", ["stocks", "strategy"])
def test_copied_example_stocks_or_rules_still_count_as_examples(app: Path, copied: str) -> None:
    folder = app.parent / "t2-config"
    shutil.copy(app / "examples" / f"{copied}.example.yaml", folder / f"{copied}.yaml")
    assert load_configuration("../t2-config", app).is_example


@pytest.mark.parametrize(
    ("name", "old", "new", "problem"),
    [
        ("strategy", "\nsell:", "\nshared: {}\nsell:", "no others"),
        ("strategy", "  global_limits:", "  global_limit:", "no others"),
        ("strategy", "    max_trades_per_run: 1", "    max_trade_per_run: 1", "is not a setting"),
        ("strategy", "    max_trades_per_run: 1", "    # gone", "max_trades_per_run: is missing"),
        ("strategy", "min_cash_reserve_gbp: 500.0", "min_cash_reserve_gbp: '500'", "a number"),
        ("strategy", "min_cash_reserve_gbp: 500.0", "min_cash_reserve_gbp: .nan", "a number"),
        ("strategy", "max_trades_per_run: 1", "max_trades_per_run: true", "a whole number"),
        ("strategy", "max_cash_deploy_pct: 2.0", "max_cash_deploy_pct: 200", "from 0.01 to 100"),
        # Without its sign, nearly every day would count as a fall
        ("strategy", "min_daily_dip_pct: -4.0", "min_daily_dip_pct: 4.0", "from -100 to -0.01"),
        # Anything that isn't "limit" would be sent as a market order
        ("strategy", "order_type: limit", "order_type: Limit", "one of limit, market"),
        ("strategy", "require_rising_trend_sma: false", "require_rising_trend_sma:", "a bool"),
        ("strategy", "trade_weekday: tuesday", "trade_weekday: tues", "trade_weekday"),
        ("strategy", "[weekly_check]", "[weekly]", "unknown session 'weekly'"),
        ("stocks", "strategy: mild", "strategy: mlid", "unknown strategy 'mlid'"),
        ("stocks", "GSKl_EQ", "ULVRl_EQ", "listed more than once"),
        ("stocks", "t212_ticker: GSKl_EQ", "t212: GSKl_EQ", "needs a t212_ticker"),
        ("stocks", "  us:", "  usa:", "unknown market 'usa'"),
        # Without quotes YAML makes it a date, which would match no day
        ("schedules", '"2027-01-01"', "2027-01-01", "must be a date in quotes"),
        ("schedules", "    action: trade", "    action: trad", "action must be one of"),
        ("schedules", "uk_midday:", "uk/midday:", "session's name"),
        ("schedules", '12:00 Europe/London"', '12:00\\nUnit=x"', "one line"),
        ("schedules", "[uk, europe]", "[uk, asia]", "markets must list"),
        ("schedules", "[deep_value]", "[deep]", "unknown strategy 'deep'"),
        ("schedules", "sessions:", "sessions: [", "not valid YAML"),
    ],
)
def test_mistakes_in_the_folder_stop_the_run(
    app: Path, name: str, old: str, new: str, problem: str
) -> None:
    edit(app.parent / "t2-config" / f"{name}.yaml", old, new)
    with pytest.raises(ConfigError, match=problem):
        load_configuration("../t2-config", app)


def reports(base: Path) -> list[dict[str, Any]]:
    return [json.loads(path.read_text()) for path in (base / "runs").glob("*.json")]


def test_examples_never_place_an_order(
    notifier: FakeNotifier,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    t2_contract_dirs: Path,
) -> None:
    source = {"folder": "examples", "example": True, "commit": None}
    use(monkeypatch, make_config(is_example=True, source=source))

    def no_client(*args: object, **kwargs: object) -> None:
        raise AssertionError("reached Trading212")

    monkeypatch.setattr(main, "Trading212Client", no_client)
    assert main.main(["--session", "uk_midday", "--no-dry-run"]) == 2
    [report] = reports(t2_contract_dirs)
    assert "refusing to place real orders" in report["errors"][0]
    assert report["result"]["config"] == source


def test_a_dry_run_works_on_the_examples(
    app: Path,
    notifier: FakeNotifier,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    t2_contract_dirs: Path,
) -> None:
    use(monkeypatch, load_configuration(None, app))
    assert main.main(["--session", "uk_midday", "--dry-run"]) == 0
    [report] = reports(t2_contract_dirs)
    assert report["result"]["config"]["example"] is True


@pytest.mark.parametrize(("action", "orders"), [("trade", 1), ("analyse", 0)])
def test_an_analyse_session_places_and_cancels_nothing(
    notifier: FakeNotifier,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    t2_contract_dirs: Path,
    action: str,
    orders: int,
) -> None:
    sent: list[str] = []

    async def place(self: FakeCycleClient, **kwargs: Any) -> Any:
        from t2d2_client.models import Order

        sent.append(kwargs["ticker"])
        return Order.model_validate({"id": 5, "ticker": kwargs["ticker"], "type": "LIMIT"})

    monkeypatch.setattr(FakeCycleClient, "place_limit_order", place, raising=False)
    monkeypatch.setattr(AlgoEngine, "rank_decisions", lambda self, decisions: [make_buy("AAA")])
    notifier.config.stocks = {"markets": {}}
    notifier.config.schedules["sessions"]["eu_morning"]["action"] = action

    assert main.main(["--session", "eu_morning", "--no-dry-run"]) == 0

    assert len(sent) == orders
    assert any(m.startswith("[DRY RUN]") for m in notifier.messages) is (action == "analyse")
    [report] = reports(t2_contract_dirs)
    assert report["dry_run"] is (action == "analyse")


def test_an_unknown_session_exits_2(
    notifier: FakeNotifier,  # noqa: F811
    t2_contract_dirs: Path,
) -> None:
    assert main.main(["--session", "asia_morning"]) == 2
    [report] = reports(t2_contract_dirs)
    assert "Unknown session: asia_morning" in report["errors"][0]


def test_a_blackout_date_is_recognised() -> None:
    today = date.today().isoformat()
    schedules = {"sessions": {}, "blackout_dates": {"uk": [today], "us": None}}
    assert main.is_blackout(schedules, ["europe", "uk"])
    assert not main.is_blackout(schedules, ["us", "europe"])


def test_the_schedule_lists_enabled_sessions_only(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    use(monkeypatch, make_config())
    assert main.main(["--show-schedule"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "uk_midday": "Mon..Fri 12:00 Europe/London",
        "us_midday": "Mon..Fri 12:30 America/New_York",
        "weekly_check": "Tue 15:00 Europe/London",
    }


def _render(out: Path, app_dir: Path = APP_DIR) -> list[Path]:
    spec = importlib.util.spec_from_file_location("render", APP_DIR / "deploy/systemd/render.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return list(module.render(out, app_dir))


def test_timers_follow_the_private_folder(
    app: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "t2-config"
    edit(folder / "schedules.yaml", "Mon..Fri 12:00 Europe/London", "Mon..Fri 11:15 Europe/London")
    monkeypatch.setenv("T2_CONFIG_DIR", str(folder))
    written = {path.name: path.read_text() for path in _render(tmp_path / "units")}
    assert set(written) == {
        "t2d2@.service",
        "t2d2-uk_midday.timer",
        "t2d2-us_midday.timer",
        "t2d2-weekly_check.timer",
    }
    assert "OnCalendar=Mon..Fri 11:15 Europe/London\n" in written["t2d2-uk_midday.timer"]
    # The sessions get the same folder as their timers, whatever the app's .env says.
    assert f'[Service]\nEnvironment="T2_CONFIG_DIR={folder}"\n' in written["t2d2@.service"]


def test_without_a_folder_the_service_names_none(
    app: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    give_own_config(app)
    monkeypatch.delenv("T2_CONFIG_DIR", raising=False)
    written = {path.name: path.read_text() for path in _render(tmp_path / "units", app)}
    assert "T2_CONFIG_DIR" not in written["t2d2@.service"]
    assert "t2d2-uk_midday.timer" in written


def test_making_the_timers_never_loads_the_env_file(app: Path, tmp_path: Path) -> None:
    """A deploy must not touch ``.env``, so nothing that could load it may even be imported."""
    folder = tmp_path / "t2-config"
    edit(folder / "schedules.yaml", "Mon..Fri 12:00 Europe/London", "Mon..Fri 11:15 Europe/London")
    (app / ".env").write_text(f"T2_CONFIG_DIR={folder}\n")
    code = (
        "import runpy, sys\n"
        "seen = []\n"
        "sys.addaudithook(lambda event, args: seen.append(str(args[0]))"
        " if event == 'open' and str(args[0]).endswith('.env') else None)\n"
        "sys.argv = sys.argv[1:]\n"
        "try:\n"
        "    runpy.run_path(sys.argv[0], run_name='__main__')\n"
        "except SystemExit as exc:\n"
        "    assert not exc.code, exc.code\n"
        "assert not seen, seen\n"
        "assert not {'dotenv', 'scheduler.main'} & set(sys.modules)\n"
    )
    script = APP_DIR / "deploy/systemd/render.py"
    env = {name: value for name, value in os.environ.items() if name != "T2_CONFIG_DIR"}
    subprocess.run(
        [sys.executable, "-c", code, str(script), str(tmp_path / "units"), str(app)],
        check=True,
        env=env,
        cwd=app,
    )
    timer = (tmp_path / "units" / "t2d2-uk_midday.timer").read_text()
    assert "12:00" in timer  # from the examples, not the folder that .env names


def test_a_broken_schedule_makes_no_timers(
    app: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    edit(tmp_path / "t2-config" / "schedules.yaml", "    action: trade", "    action: trad")
    monkeypatch.setenv("T2_CONFIG_DIR", str(tmp_path / "t2-config"))
    with pytest.raises(SystemExit, match="action must be one of"):
        _render(tmp_path / "units")
    assert not (tmp_path / "units").exists()
