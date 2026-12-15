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
"""Documentation-sync mandate enforcement (diff-scoped).

The continuity mandate requires that changes to linters, workflow steps,
scanner setup, or architecture-pattern configuration update the owning
canonical document in the same change. This check is the mechanical
enforcement: when a trigger path changes and neither ``AGENTS.md`` nor
``docs/scanner_setup.md`` changes with it, the gate fails with the mandate
reference. It runs in the differential (fast) gate where the changed-file
set is known; the full suite does not re-run it because there is no
meaningful diff scope there.

Regression net origin: a workflow-step addition shipped without the doc
update and was caught only by remote review — exactly the shift-left
failure mode this gate exists to prevent.
"""

from __future__ import annotations

import sys
from pathlib import Path

# Paths whose modification constitutes a workflow/scanner configuration
# change under the mandate. Test fixtures and documentation files themselves
# never trigger.
_TRIGGER_PREFIXES = (
    ".github/workflows/",
    ".githooks/",
    ".agents/rules/",
    ".semgrep/",
    "scripts/checks/",
)
_TRIGGER_FILES = {
    "run_checks.sh",
    "pyproject.toml",
    "bandit.yaml",
    "sonar-project.properties",
    ".sonarcloud.properties",
}
_CANONICAL_DOCS = {"AGENTS.md", "docs/scanner_setup.md"}


def _is_trigger(path: str) -> bool:
    if "test" in Path(path).parts or path.endswith(".md"):
        return False
    if path in _TRIGGER_FILES:
        return True
    return any(path.startswith(prefix) for prefix in _TRIGGER_PREFIXES)


def evaluate(changed_files: list[str]) -> list[str]:
    """Return violation messages for a changed-file list."""
    triggers = [path for path in changed_files if _is_trigger(path)]
    if not triggers:
        return []
    docs_present = [path for path in changed_files if path in _CANONICAL_DOCS]
    if docs_present:
        return []
    joined = ", ".join(sorted(triggers)[:5])
    return [
        "workflow/scanner configuration changed without a canonical documentation update "
        f"({joined}) — the continuity mandate requires AGENTS.md or docs/scanner_setup.md "
        "in the same change"
    ]


def main(stdin_lines: list[str]) -> int:
    changed = [line.strip() for line in stdin_lines if line.strip()]
    violations = evaluate(changed)
    if violations:
        print("[Docs Sync] FAILURES:")
        for violation in violations:
            print(f"  - {violation}")
        return 1
    print("[Docs Sync] workflow/scanner changes carry their canonical documentation updates.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.stdin.read().splitlines()))
