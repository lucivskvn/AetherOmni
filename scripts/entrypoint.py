# Copyright (c) 2026 KORDA Contributors.
#
# This file is part of KORDA.
#
# KORDA is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as
# published by the Free Software Foundation, either version 3 of the
# License, or (at your option) any later version.
#
# KORDA is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with KORDA.  If not, see <https://www.gnu.org/licenses/>.

"""Shell-free production startup for the Cloud Run web service."""

from __future__ import annotations

import os
import subprocess  # nosec B404
import sys
from typing import NoReturn


def _debug_enabled() -> bool:
    return os.getenv("DJANGO_DEBUG", "False").lower() == "true"


def _gunicorn_command() -> list[str]:
    workers = os.getenv("GUNICORN_WORKERS", "2")
    if workers not in {"1", "2", "3", "4"}:
        workers = "2"
    raw_timeout = os.getenv("GUNICORN_TIMEOUT", "120").strip()
    timeout_val = int(raw_timeout) if raw_timeout.isdigit() else 120
    timeout_str = str(max(60, min(timeout_val, 3600)))
    command = [
        "gunicorn",
        "--bind",
        ":8080",
        "--workers",
        workers,
        "--threads",
        "4",
        "--timeout",
        timeout_str,
    ]
    if not _debug_enabled():
        command.extend(["--log-level", "warning"])
    return [*command, "core.wsgi:application"]


MANAGE_PY = "manage.py"


def _run_migrations() -> None:
    # interpreter, script, and arguments are fixed constants
    subprocess.run([sys.executable, MANAGE_PY, "migrate", "--noinput"], check=True, timeout=120)  # nosec B603


def _start_database_initialization() -> None:
    # interpreter and bootstrap script are fixed constants
    subprocess.Popen([sys.executable, "init_surreal.py"])  # nosec B603


ALLOWED_COMMANDS: dict[tuple[str, ...], list[str]] = {
    (MANAGE_PY, "backup_surreal"): [sys.executable, MANAGE_PY, "backup_surreal"],
}


def main() -> NoReturn:
    if len(sys.argv) > 1:
        key = tuple(sys.argv[1:])
        allowed = ALLOWED_COMMANDS.get(key)
        if allowed is None:
            raise SystemExit(f"Unsupported entrypoint command: {key!r}")
        os.execv(sys.executable, allowed)  # noqa: S606 # nosec B606
    if os.getenv("RUN_MIGRATIONS_ON_STARTUP", "True").lower() == "true":
        _run_migrations()
        _start_database_initialization()
    command = _gunicorn_command()
    # executable and arguments are constructed from fixed constants
    os.execvp(command[0], command)  # noqa: S606 # nosec B606


if __name__ == "__main__":
    main()
