"""Render T2-D2's systemd units: the session service, and one timer per enabled session.

Run by t2-hq's bin/t2-deploy with the deployed app's Python:

    .venv/bin/python deploy/systemd/render.py OUT_DIR APP_DIR

The times come from the same configuration that the sessions use: the folder that
``T2_CONFIG_DIR`` names in this script's environment, or else this repository's ``config/``. The
folder is also written into the service, so a session can't start on a different one. A schedule
change takes effect at the next deploy.

This never loads the app's ``.env``: a deploy must not touch it. Don't import ``scheduler.main``
here, which does.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from scheduler.configuration import ConfigError, load_configuration
from scheduler.t2config import SETTING

TIMER = """\
# Rendered by deploy/systemd/render.py from schedules.yaml; don't edit.
[Unit]
Description=T2-D2 {session} session

[Timer]
OnCalendar={schedule}
Unit=t2d2@{session}.service
AccuracySec=1s
# A session missed while the machine was off or asleep is skipped, not fired late.
Persistent=false

[Install]
WantedBy=timers.target
"""


def service_setting(folder: str) -> str:
    """The service's line for ``T2_CONFIG_DIR``, which takes precedence over the app's ``.env``."""
    if any(character in folder for character in '\n\r"\\'):
        raise SystemExit(f"{SETTING} has a character that can't be used in a systemd unit")
    return f'Environment="{SETTING}={folder.replace("%", "%%")}"\n'


def render(out_dir: Path, app_dir: Path) -> list[Path]:
    """Write the units into ``out_dir`` and return their paths."""
    here = Path(__file__).resolve().parent
    folder = os.environ.get(SETTING, "").strip()
    try:
        sessions = load_configuration(folder, app_dir).schedules["sessions"]
    except ConfigError as exc:
        raise SystemExit(f"Configuration error: {exc}") from exc
    out_dir.mkdir(parents=True, exist_ok=True)
    service = (here / "t2d2@.service").read_text().replace("@APP_DIR@", str(app_dir))
    if folder:
        service = service.replace("[Service]\n", "[Service]\n" + service_setting(folder), 1)
    written = [out_dir / "t2d2@.service"]
    written[0].write_text(service)

    for session, cfg in sessions.items():
        if not cfg.get("enabled", True):
            continue
        timer = out_dir / f"t2d2-{session}.timer"
        timer.write_text(TIMER.format(session=session, schedule=cfg["schedule"]))
        written.append(timer)
    return written


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: render.py OUT_DIR APP_DIR", file=sys.stderr)
        return 2
    for path in render(Path(argv[0]), Path(argv[1]).resolve()):
        print(path)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
