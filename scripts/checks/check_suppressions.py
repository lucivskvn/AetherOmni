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

"""Reject newly introduced static-analysis suppressions without a rule identifier."""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess  # nosec B404
import sys
from pathlib import Path

# Safe: fixed Git-only subprocess calls below are audited individually.
ROOT = Path(__file__).resolve().parents[2]
GIT = shutil.which("git")
RULES = (
    (
        re.compile(r"#\s*nosec\b", re.IGNORECASE),
        re.compile(r"#\s*nosec\s+B\d{3}(?:\s+B\d{3})*\b", re.IGNORECASE),
        "nosec B123",
        None,
    ),
    (
        re.compile(r"#\s*nosemgrep\b", re.IGNORECASE),
        re.compile(r"#\s*nosemgrep:\s*[^\s]+\s+--\s+\S+", re.IGNORECASE),
        "nosemgrep: rule-id -- reason",
        None,
    ),
    (
        re.compile(r"#\s*NOSONAR\b"),
        re.compile(r"#\s*NOSONAR\s+[^\s]+\s+--\s+\S+"),
        "NOSONAR rule-id -- reason",
        None,
    ),
    # The double-slash marker covers JavaScript single-line comments and the
    # HTML/Django-template comment embeddings: SonarHTML's line scanner keys
    # on the literal double-slash suppression text regardless of the enclosing
    # comment idiom, so every one of those suppressions would otherwise escape
    # this governance entirely (audit round 13). The idioms are spelled out
    # here only indirectly because a literal example self-matches this rule.
    (
        re.compile(r"//\s*NOSONAR\b"),
        re.compile(r"//\s*NOSONAR\s+[^\s]+\s+--\s+\S+"),
        "//NOSONAR rule-id -- reason",
        None,
    ),
    # Round-14 dialects (GATE-F4): the four most common suppression vectors
    # were ungoverned — a bare form of any of these silences an entire linter
    # class with no audit trail. Scoped by extension: suppression syntax only
    # exists in its own language, and scoping keeps documentation prose that
    # legitimately discusses these tokens out of the gate.
    (
        re.compile(r"#\s*noqa\b"),
        re.compile(r"#\s*noqa:\s*[A-Z]+\d+"),
        "noqa: CODE123",
        (".py",),
    ),
    (
        re.compile(r"#\s*type:\s*ignore\b"),
        re.compile(r"#\s*type:\s*ignore\[[^\]]+\]"),
        "type: ignore[error-code]",
        (".py",),
    ),
    (
        re.compile(r"#\s*pragma:\s*no\s+cover\b"),
        re.compile(r"#\s*pragma:\s*no\s+cover\s+--\s+\S+"),
        "pragma: no cover -- reason",
        (".py",),
    ),
    (
        re.compile(r"eslint-disable(?:-next-line)?\b"),
        re.compile(r"eslint-disable(?:-next-line)?\s+[\w@/-]"),
        "eslint-disable-next-line rule-name",
        (".js", ".html"),
    ),
)


def _parse_diff_added_lines(diff: str) -> list[tuple[str, int, str]]:
    path = ""
    line_number = 0
    result: list[tuple[str, int, str]] = []
    for line in diff.splitlines():
        if line.startswith("+++ b/"):
            path = line[6:]
        elif line.startswith("@@"):
            match = re.search(r"\+(\d+)", line)
            line_number = int(match.group(1)) if match else 0
        elif line.startswith("+") and not line.startswith("+++"):
            result.append((path, line_number, line[1:]))
            line_number += 1
        elif not line.startswith("-"):
            line_number += 1
    return result


def _read_untracked_files() -> list[tuple[str, int, str]]:
    if GIT is None:
        return []
    untracked = subprocess.run(  # nosec B603
        [GIT, "ls-files", "--others", "--exclude-standard"],
        cwd=ROOT,
        capture_output=True,
        check=True,
        text=True,
        timeout=30,
    ).stdout.splitlines()
    result: list[tuple[str, int, str]] = []
    for path in untracked:
        file_path = ROOT / path
        if file_path.is_file():
            try:
                lines = file_path.read_text(encoding="utf-8").splitlines()
            except UnicodeDecodeError:
                print(f"[check_suppressions] WARNING: skipping non-UTF-8 file {path}", file=sys.stderr)
                continue
            result.extend((path, index, line) for index, line in enumerate(lines, 1))
    return result


def changed_lines(base: str | None = None) -> list[tuple[str, int, str]]:
    """Return added lines from tracked changes and all lines from untracked files.

    ``base`` switches the diff anchor from worktree-vs-HEAD (local pre-push)
    to merge-base-vs-HEAD against the given ref — the CI pull-request shape,
    where the checkout is clean and a worktree diff would scan nothing
    (GATE-F1: without this the gate simply cannot exist in CI).
    """
    if GIT is None:
        raise RuntimeError("Git is required to validate suppressions.")
    # Safe: GIT resolves the local executable and arguments are passed as
    # distinct argv elements — never shell-interpolated. ``base`` is the one
    # non-constant input (the CI pull-request base ref): it is validated
    # against a strict ref shape and resolved to a literal commit sha, so a
    # hostile or malformed ref can neither inject a git flag nor smuggle
    # metacharacters into the diff invocation.
    if base:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}", base) or base.startswith("-") or ".." in base:
            raise RuntimeError(f"Invalid merge base ref for suppression scan: {base!r}")
        resolved = subprocess.run(  # nosec B603
            [GIT, "rev-parse", "--verify", "--end-of-options", f"{base}^{{commit}}"],
            cwd=ROOT,
            capture_output=True,
            check=True,
            text=True,
            timeout=30,
        ).stdout.strip()
        if not re.fullmatch(r"[0-9a-f]{40}", resolved):
            raise RuntimeError(f"Merge base ref did not resolve to a commit sha: {base!r}")
        diff_args = [GIT, "diff", "--unified=0", f"{resolved}...HEAD"]
    else:
        diff_args = [GIT, "diff", "--unified=0", "HEAD"]
    diff = subprocess.run(  # nosec B603
        diff_args,
        cwd=ROOT,
        capture_output=True,
        check=True,
        text=True,
        timeout=30,
    ).stdout
    return _parse_diff_added_lines(diff) + _read_untracked_files()


def tracked_lines() -> list[tuple[str, int, str]]:
    """Return every tracked text source line for a scheduled debt audit."""
    if GIT is None:
        raise RuntimeError("Git is required to validate suppressions.")
    paths = subprocess.run(  # nosec B603
        [GIT, "ls-files"], cwd=ROOT, capture_output=True, check=True, text=True, timeout=30
    ).stdout.splitlines()
    result: list[tuple[str, int, str]] = []
    for path in paths:
        file_path = ROOT / path
        if not file_path.is_file():
            continue
        try:
            result.extend(
                (path, index, line) for index, line in enumerate(file_path.read_text(encoding="utf-8").splitlines(), 1)
            )
        except UnicodeDecodeError:
            print(f"[check_suppressions] WARNING: skipping non-UTF-8 file {path}", file=sys.stderr)
            continue
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--all", action="store_true", help="Audit tracked source as well as new changes.")
    parser.add_argument(
        "--base", default=None, help="Diff merge-base-vs-HEAD against this ref (CI pull-request shape)."
    )
    args = parser.parse_args([] if argv is None else argv)
    violations: list[str] = []
    lines = tracked_lines() if args.all else changed_lines(args.base)
    for path, line_number, line in lines:
        suffix = Path(path).suffix.lower()
        for marker, valid, example, scopes in RULES:
            if scopes is not None and suffix not in scopes:
                continue
            if marker.search(line) and not valid.search(line):
                violations.append(f"{path}:{line_number}: suppression must use `{example}`")

    if violations:
        print(
            "New static-analysis suppressions require a precise rule ID; Semgrep and SonarQube suppressions also require a reason:",
            file=sys.stderr,
        )
        print("\n".join(violations), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
