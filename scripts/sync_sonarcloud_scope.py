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

"""Verify or apply SonarCloud project scope settings from sonar-project.properties.

Automatic Analysis ignores sonar-project.properties and wildcard scope patterns
cannot be represented in .sonarcloud.properties. This utility mirrors the
wildcard scope keys into SonarCloud project settings without printing or
persisting credentials.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import shutil
import subprocess  # nosec B404
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
PROPERTIES_FILE = ROOT / "sonar-project.properties"
SCOPE_KEYS = ("sonar.exclusions", "sonar.test.inclusions", "sonar.cpd.exclusions")
API_ROOT = "https://sonarcloud.io/api"


class ScopeSyncError(RuntimeError):
    """SonarCloud scope synchronization cannot be completed safely."""


def _logical_property_lines(text: str) -> list[str]:
    logical_lines: list[str] = []
    pending = ""
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("#", "!")):
            continue
        continued = line.endswith("\\") and not line.endswith("\\\\")
        pending += line[:-1] if continued else line
        if not continued:
            logical_lines.append(pending)
            pending = ""
    if pending:
        logical_lines.append(pending)
    return logical_lines


def load_scope(path: Path = PROPERTIES_FILE) -> dict[str, list[str]]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ScopeSyncError(f"Cannot read {path}.") from exc

    properties: dict[str, str] = {}
    for line in _logical_property_lines(text):
        key, separator, value = line.partition("=")
        if separator:
            properties[key.strip()] = value.strip()

    missing = [key for key in SCOPE_KEYS if key not in properties]
    if missing:
        raise ScopeSyncError(f"Missing scope keys in {path}: {', '.join(missing)}")
    return {key: [entry.strip() for entry in properties[key].split(",") if entry.strip()] for key in SCOPE_KEYS}


def load_project_key(path: Path = PROPERTIES_FILE) -> str:
    scope_text = path.read_text(encoding="utf-8")
    for line in _logical_property_lines(scope_text):
        key, separator, value = line.partition("=")
        if separator and key.strip() == "sonar.projectKey" and value.strip():
            return value.strip()
    raise ScopeSyncError("sonar.projectKey is missing from sonar-project.properties.")


def load_token() -> str | None:
    return os.environ.get("SONARCLOUD_TOKEN", "").strip() or None


def _sonar_cli_path() -> str:
    executable = shutil.which("sonar")
    if not executable:
        raise ScopeSyncError("SonarQube CLI is unavailable; install it or set SONARCLOUD_TOKEN for ephemeral use.")
    return executable


def _run_sonar_api(method: str, endpoint: str) -> dict[str, Any]:
    command = [_sonar_cli_path(), "api", method, endpoint]
    try:
        completed = subprocess.run(  # nosec B603
            command,
            capture_output=True,
            check=False,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ScopeSyncError("SonarQube CLI API request could not be completed.") from exc
    if completed.returncode != 0:
        detail = completed.stderr.strip().replace("\n", " ")[:300]
        raise ScopeSyncError(f"SonarQube CLI API request failed: {detail or 'no error detail'}")
    raw = completed.stdout.strip()
    if not raw:
        return {}
    try:
        payload = json.loads(raw)
    except ValueError as exc:
        raise ScopeSyncError("SonarQube CLI API returned invalid JSON.") from exc
    if not isinstance(payload, dict):
        raise ScopeSyncError("SonarQube CLI API returned an unexpected payload.")
    return payload


def _verify_cli_sonarcloud_connection() -> None:
    command = [_sonar_cli_path(), "auth", "status", "--format", "json"]
    try:
        completed = subprocess.run(  # nosec B603
            command,
            capture_output=True,
            check=False,
            text=True,
            timeout=20,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ScopeSyncError("SonarQube CLI authentication status could not be verified.") from exc
    if completed.returncode != 0:
        raise ScopeSyncError(
            "SonarQube CLI is not authenticated; run the SonarCloud login flow documented in docs/scanner_setup.md."
        )
    try:
        status = json.loads(completed.stdout)
    except ValueError as exc:
        raise ScopeSyncError("SonarQube CLI returned invalid authentication status JSON.") from exc
    if status.get("status") != "connected" or status.get("server") != "https://sonarcloud.io":
        raise ScopeSyncError(
            "SonarQube CLI must be actively connected to https://sonarcloud.io before synchronizing project scope."
        )


def _request(path: str, token: str | None, data: list[tuple[str, str]] | None = None) -> dict[str, Any]:
    if not token:
        _verify_cli_sonarcloud_connection()
        endpoint = f"/api/{path}"
        method = "get"
        if data is not None:
            method = "post"
            separator = "&" if "?" in endpoint else "?"
            endpoint = f"{endpoint}{separator}{urllib.parse.urlencode(data)}"
        return _run_sonar_api(method, endpoint)

    credentials = base64.b64encode(f"{token}:".encode()).decode()
    body = urllib.parse.urlencode(data).encode() if data is not None else None
    request = urllib.request.Request(
        f"{API_ROOT}/{path}",
        data=body,
        headers={"Authorization": f"Basic {credentials}"},
        method="POST" if data is not None else "GET",
    )
    try:
        # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected -- fixed HTTPS SonarCloud host; only the API path is dynamic
        with urllib.request.urlopen(request, timeout=20) as response:  # nosec B310
            raw = response.read().decode()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")[:300]
        raise ScopeSyncError(f"SonarCloud API returned HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise ScopeSyncError("SonarCloud API could not be reached.") from exc
    if not raw:
        return {}
    try:
        payload = json.loads(raw)
    except ValueError as exc:
        raise ScopeSyncError("SonarCloud API returned invalid JSON.") from exc
    if not isinstance(payload, dict):
        raise ScopeSyncError("SonarCloud API returned an unexpected payload.")
    return payload


def current_scope(project_key: str, token: str | None) -> dict[str, list[str]]:
    query = urllib.parse.urlencode({"component": project_key, "keys": ",".join(SCOPE_KEYS)})
    payload = _request(f"settings/values?{query}", token)
    entries = []
    for collection in (payload.get("settings"), payload.get("componentSettings")):
        if isinstance(collection, list):
            entries.extend(collection)
    current: dict[str, list[str]] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        key = entry.get("key")
        values = entry.get("values")
        value = entry.get("value")
        if key in SCOPE_KEYS:
            if isinstance(values, list):
                current[key] = sorted(str(item) for item in values)
            elif isinstance(value, str):
                current[key] = sorted(part.strip() for part in value.split(",") if part.strip())
    return current


def apply_scope(project_key: str, token: str | None, desired: dict[str, list[str]]) -> None:
    for key in SCOPE_KEYS:
        data = [("component", project_key), ("key", key), *[("values", value) for value in desired[key]]]
        _request("settings/set", token, data)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="write missing or changed project settings")
    args = parser.parse_args(argv)

    try:
        desired = {key: sorted(values) for key, values in load_scope().items()}
        project_key = load_project_key()
        token = load_token()
        current = current_scope(project_key, token)
        drift = {
            key: {"current": current.get(key, []), "desired": desired[key]}
            for key in SCOPE_KEYS
            if current.get(key, []) != desired[key]
        }
        if not drift:
            print(f"SonarCloud scope settings are synchronized for {project_key}.")
            return 0
        if not args.apply:
            print(f"SonarCloud scope settings drifted for {project_key}:", file=sys.stderr)
            for key, change in drift.items():
                print(f"  {key}: current={change['current']} desired={change['desired']}", file=sys.stderr)
            print("Run scripts/sync_sonarcloud_scope.py --apply after reviewing the diff.", file=sys.stderr)
            return 1
        apply_scope(project_key, token, desired)
        verified = current_scope(project_key, token)
        failed = [key for key in SCOPE_KEYS if verified.get(key, []) != desired[key]]
        if failed:
            raise ScopeSyncError(f"Post-apply verification failed for: {', '.join(failed)}")
    except ScopeSyncError as exc:
        print(f"SonarCloud scope sync failed: {exc}", file=sys.stderr)
        return 1

    print(f"SonarCloud scope settings applied for {project_key}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
