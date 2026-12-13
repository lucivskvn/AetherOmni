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

"""Remove source-suppressed SARIF results before uploading to GitHub code scanning."""

from __future__ import annotations

import argparse
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any


class SarifFilterError(RuntimeError):
    pass


def _is_source_suppressed(result: Any) -> bool:
    suppressions = result.get("suppressions") if isinstance(result, dict) else None
    if not isinstance(suppressions, list):
        return False
    return any(isinstance(suppression, dict) and suppression.get("kind") == "inSource" for suppression in suppressions)


def _partition_suppressed_results(results: list[Any]) -> tuple[list[Any], int]:
    kept = []
    removed = 0
    for result in results:
        if _is_source_suppressed(result):
            removed += 1
        else:
            kept.append(result)
    return kept, removed


def filter_suppressed_results(payload: dict[str, Any]) -> tuple[dict[str, Any], int]:
    if not isinstance(payload.get("runs"), list):
        raise SarifFilterError("SARIF payload does not contain a runs list.")

    removed = 0
    for run in payload["runs"]:
        if not isinstance(run, dict) or "results" not in run:
            continue
        results = run["results"]
        if not isinstance(results, list):
            raise SarifFilterError("SARIF run results must be a list.")
        run["results"], run_removed = _partition_suppressed_results(results)
        removed += run_removed
    return payload, removed


def _iter_execution_notifications(run: dict[str, Any]):
    for invocation in run.get("invocations", []):
        if isinstance(invocation, dict):
            yield from invocation.get("toolExecutionNotifications", [])


def _syntax_error_path(notification: Any) -> str | None:
    if not isinstance(notification, dict):
        return None
    descriptor = notification.get("descriptor")
    message = notification.get("message")
    if not isinstance(descriptor, dict) or descriptor.get("id") != "Syntax error" or not isinstance(message, dict):
        return None
    match = re.search(r"Syntax error at line ([^:\n]+\.py):\d+", message.get("text", ""))
    return match.group(1) if match else None


def python_syntax_error_paths(payload: dict[str, Any]) -> list[str]:
    paths: set[str] = set()
    for run in payload.get("runs", []):
        if not isinstance(run, dict):
            continue
        for notification in _iter_execution_notifications(run):
            path = _syntax_error_path(notification)
            if path:
                paths.add(path)
    return sorted(paths)


PROJECT_ROOT = Path(__file__).resolve().parent.parent
TEMP_ROOT = Path(tempfile.gettempdir()).resolve()
SARIF_FILENAME = "semgrep.sarif"


def _within_root(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _rebuild_directory_from_root(root: Path, target: Path) -> Path:
    """Rebuild an existing directory path from filesystem entries.

    Returning directory-entry paths rather than the CLI-derived candidate keeps
    agent-supplied path text out of the eventual filesystem sink after the
    containment proof has already established that ``target`` is canonical and
    inside ``root``.
    """
    relative = target.relative_to(root)
    current = root
    for part in relative.parts:
        next_directory = None
        with os.scandir(current) as entries:
            for entry in entries:
                if entry.name == part and entry.is_dir(follow_symlinks=False):
                    next_directory = Path(entry.path)
                    break
        if next_directory is None:
            raise SarifFilterError(f"directory path component is not present under the allowed root: {part}")
        current = next_directory
    return current


def _resolve_sarif_path(path: Path, *, purpose: str) -> Path:
    """Resolve a Semgrep SARIF path inside the repository or system temp root.

    This utility has a deliberately narrow contract: it only processes files
    named ``semgrep.sarif`` beneath the project checkout or the system temp
    tree. That prevents agent- or automation-supplied paths from redirecting
    reads/writes to unrelated files while preserving the CI and local-scan use
    cases. The returned path is rebuilt from trusted roots and directory
    entries, with a constant filename, rather than reused from CLI input.
    """
    resolved = path.expanduser().resolve()
    if resolved.name != SARIF_FILENAME:
        raise SarifFilterError(f"{purpose} path must be named {SARIF_FILENAME}: {path}")

    for root in (PROJECT_ROOT, TEMP_ROOT):
        if not _within_root(resolved, root):
            continue
        trusted_parent = _rebuild_directory_from_root(root, resolved.parent)
        return trusted_parent / SARIF_FILENAME

    raise SarifFilterError(f"{purpose} path must remain inside the project checkout or system temp directory: {path}")


def _resolve_input_path(path: Path) -> Path:
    resolved = _resolve_sarif_path(path, purpose="input")
    if not resolved.is_file():
        raise SarifFilterError(f"input path is not a readable Semgrep SARIF file: {path}")
    return resolved


def _resolve_output_path(path: Path) -> Path:
    resolved = _resolve_sarif_path(path, purpose="output")
    if resolved.exists() and not resolved.is_file():
        raise SarifFilterError(f"output path is not a regular file: {path}")
    return resolved


def write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        temporary.write_text(json.dumps(payload, separators=(",", ":")) + "\n", encoding="utf-8")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, help="SARIF file to read")
    parser.add_argument("output", type=Path, nargs="?", help="SARIF file to write; defaults to in-place")
    args = parser.parse_args(argv)

    try:
        input_path = _resolve_input_path(args.input)
        output_path = _resolve_output_path(args.output or input_path)
        payload = json.loads(input_path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise SarifFilterError("SARIF root must be an object.")
        filtered, removed = filter_suppressed_results(payload)
        write_json_atomic(output_path, filtered)
    except (OSError, ValueError, SarifFilterError) as exc:
        print(f"Failed to filter SARIF suppressions: {exc}")
        return 1

    syntax_error_paths = python_syntax_error_paths(filtered)
    print(f"Filtered {removed} source-suppressed SARIF result(s) from {input_path}.")
    if syntax_error_paths:
        print("Semgrep could not parse Python source file(s): " + ", ".join(syntax_error_paths))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
