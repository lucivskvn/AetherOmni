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
"""Runtime-grammar conformance check for infra components on divergent runtimes.

The repository interpreter targets modern Python, so repo-wide tooling (ruff
format in particular) happily emits syntax that newer grammars accept — e.g.
PEP 758 parenthesis-less multi-except, valid from 3.14. Any infra component
deployed onto an *older* runtime breaks at import time when that syntax slips
in, and neither compileall nor the test suite notices because both run on the
new interpreter. This check parses such components under their deployment
target's feature grammar so the mismatch fails here instead of in production.

Regression net origin: the hardstop reference copy was nearly merged with a
3.14-only except clause while targeting the python311 Cloud Functions runtime.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

# Deployment targets that diverge from the repository interpreter. The tuple is
# the (major, minor) feature grammar of the target runtime — keep it in lockstep
# with the runtime declared in the component's deployment configuration/runbook.
RUNTIME_TARGETS: dict[str, tuple[int, int]] = {
    # infra/hardstop/README.md deploys onto the python311 Cloud Functions runtime.
    "infra/hardstop": (3, 11),
}


def _python_files(directory: Path) -> list[Path]:
    return sorted(p for p in directory.rglob("*.py") if "__pycache__" not in p.parts)


def main() -> int:
    failures: list[str] = []
    checked = 0
    for rel_dir, feature_version in sorted(RUNTIME_TARGETS.items()):
        directory = ROOT / rel_dir
        if not directory.is_dir():
            failures.append(f"{rel_dir}: registered runtime target directory does not exist")
            continue
        for path in _python_files(directory):
            checked += 1
            rel = path.relative_to(ROOT)
            try:
                ast.parse(path.read_text(encoding="utf-8"), filename=str(rel), feature_version=feature_version)
            except SyntaxError as exc:
                target = ".".join(str(part) for part in feature_version)
                failures.append(
                    f"{rel}:{exc.lineno}: syntax requires a newer grammar than the python{target} "
                    f"deployment target ({exc.msg})"
                )
    if failures:
        print("[Runtime Grammar] FAILURES:")
        for failure in failures:
            print(f"  - {failure}")
        return 1
    print(f"[Runtime Grammar] {checked} infra file(s) parse cleanly under their deployment-target grammars.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
