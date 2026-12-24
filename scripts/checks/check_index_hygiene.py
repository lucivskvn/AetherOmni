#!/usr/bin/env python3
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
"""Git index hygiene: nothing dependency-derived, secret-shaped, or symlinked is tracked.

Regression net origin: a worktree ``node_modules`` *symlink* was committed
because the ``.gitignore`` trailing-slash pattern matched only real
directories. ``git add -A`` in a symlinked-worktree workflow will keep
re-offering it, so the durable defense is a gate over what is actually in
the index — independent of ignore-pattern subtleties.
"""

from __future__ import annotations

import subprocess  # nosec B404 -- git ls-files invocation is required for index inventory
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

# Explicit exceptions, each requiring justification. Empty today: the index
# must stay clean rather than accumulate grandfathered entries.
ALLOWED_SYMLINKS: dict[str, str] = {}
ALLOWED_SECRET_SHAPED: dict[str, str] = {}

# Each marker must match a SINGLE path component: entries are compared against
# Path(path).parts one component at a time, so a two-component marker like
# "venv/lib" can never match — the exact dead-marker class audit round 14
# found here (GATE-F5). "venv" covers the non-dotted virtualenv directory.
_DEPENDENCY_PATH_MARKERS = ("node_modules", "__pycache__", ".venv", "venv")
_SECRET_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".keystore")
_SECRET_NAMES = {"credentials.json", "service-account.json", ".env"}


def _index_entries() -> list[tuple[str, str]]:
    result = subprocess.run(  # nosec B603 B607 -- fixed argv list, no shell, git resolved from the gate PATH deliberately
        ["git", "ls-files", "-s"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    entries: list[tuple[str, str]] = []
    for line in result.stdout.splitlines():
        parts = line.split(None, 3)
        if len(parts) == 4:
            entries.append((parts[0], parts[3]))
    return entries


def _is_secret_shaped(name: str) -> bool:
    return (
        name in _SECRET_NAMES
        or name.endswith(_SECRET_SUFFIXES)
        or (name.startswith(".env") and not name.startswith(".env.example"))
    )


def _entry_failures(mode: str, path: str) -> list[str]:
    """Classify one index entry into zero or more hygiene failure messages."""
    failures: list[str] = []
    parts = Path(path).parts
    name = parts[-1] if parts else path
    if mode == "120000" and path not in ALLOWED_SYMLINKS:
        failures.append(f"{path}: tracked symlink — commit the target content or ignore the link")
    if any(marker in parts for marker in _DEPENDENCY_PATH_MARKERS):
        failures.append(f"{path}: dependency-environment content must never be tracked")
    if name.endswith(".pyc"):
        failures.append(f"{path}: compiled Python artifact must never be tracked")
    if _is_secret_shaped(name) and path not in ALLOWED_SECRET_SHAPED:
        failures.append(f"{path}: secret-shaped filename — credentials must never enter the index")
    return failures


def main() -> int:
    failures: list[str] = []
    for mode, path in _index_entries():
        failures.extend(_entry_failures(mode, path))

    if failures:
        print("[Index Hygiene] FAILURES:")
        for failure in failures:
            print(f"  - {failure}")
        return 1
    print("[Index Hygiene] no symlinks, dependency content, or secret-shaped files tracked.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
