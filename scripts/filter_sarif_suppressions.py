#!/usr/bin/env python3
"""Remove source-suppressed SARIF results before uploading to GitHub code scanning."""

from __future__ import annotations

import argparse
import json
import os
import re
from pathlib import Path
from typing import Any


class SarifFilterError(RuntimeError):
    pass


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
        kept = []
        for result in results:
            suppressions = result.get("suppressions") if isinstance(result, dict) else None
            source_suppressed = isinstance(suppressions, list) and any(
                isinstance(suppression, dict) and suppression.get("kind") == "inSource" for suppression in suppressions
            )
            if source_suppressed:
                removed += 1
            else:
                kept.append(result)
        run["results"] = kept
    return payload, removed


def python_syntax_error_paths(payload: dict[str, Any]) -> list[str]:
    paths: set[str] = set()
    for run in payload.get("runs", []):
        if not isinstance(run, dict):
            continue
        for invocation in run.get("invocations", []):
            if not isinstance(invocation, dict):
                continue
            for notification in invocation.get("toolExecutionNotifications", []):
                if not isinstance(notification, dict) or notification.get("descriptor", {}).get("id") != "Syntax error":
                    continue
                text = notification.get("message", {}).get("text", "")
                match = re.search(r"Syntax error at line ([^:\n]+\.py):\d+", text)
                if match:
                    paths.add(match.group(1))
    return sorted(paths)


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

    input_path = args.input
    output_path = args.output or input_path
    try:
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
