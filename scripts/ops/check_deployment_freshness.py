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

"""Fail loudly when the newest main commit lacks a successful deployment build.

The Cloud Build GitHub App publishes one check-run per deployment build whose
name starts with the trigger name (``AetherOmni-main``). When the pipeline
breaks, every merge still passes its PR checks while production silently falls
behind — the December 2026 outage ran 29 consecutive failed builds over six
days before anyone noticed. This watchdog reads check-run conclusions on the
newest main commit and exits non-zero when deployment is broken or absent,
so the scheduled workflow turns red instead of production drifting unnoticed.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import UTC, datetime
from typing import Any

TRIGGER_PREFIX = "AetherOmni-main"
# A fresh merge needs tens of minutes for the Kaniko build plus quality-gate
# wait; only treat missing or unfinished builds as failures beyond this age.
GRACE_MINUTES = 120


def evaluate(run: dict[str, Any] | None, commit_age_minutes: float) -> tuple[bool, str]:
    """Decide whether deployment state is healthy for the newest main commit.

    ``run`` is the newest deployment-trigger check-run (or None when absent).
    Returns ``(healthy, explanation)``.
    """
    within_grace = commit_age_minutes < GRACE_MINUTES
    if run is None:
        if within_grace:
            return (
                True,
                f"no deployment build yet, but the commit is only {commit_age_minutes:.0f}m old (grace {GRACE_MINUTES}m)",
            )
        return (
            False,
            f"no deployment build exists for a commit {commit_age_minutes:.0f}m old; the Cloud Build trigger is not firing",
        )
    conclusion = run.get("conclusion")
    status = run.get("status")
    name = run.get("name", TRIGGER_PREFIX)
    if conclusion == "success":
        return True, f"newest deployment build succeeded ({name})"
    if conclusion in ("failure", "cancelled", "timed_out", "action_required"):
        return False, f"newest deployment build concluded '{conclusion}' ({name}); the deployment pipeline is broken"
    if status in ("in_progress", "queued", "pending", "waiting") or conclusion is None:
        if within_grace:
            return (
                True,
                f"deployment build still {status or 'starting'} for a commit {commit_age_minutes:.0f}m old (grace {GRACE_MINUTES}m)",
            )
        return False, f"deployment build stuck in '{status or 'unknown'}' for a commit {commit_age_minutes:.0f}m old"
    return False, f"deployment build in unexpected state status={status} conclusion={conclusion}"


def _api_get(url: str, token: str) -> Any:
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "User-Agent": "KORDA-Deploy-Watchdog",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected -- fixed HTTPS api.github.com host; only the API path is dynamic
    with urllib.request.urlopen(request, timeout=20) as response:  # nosec B310: api.github.com is a fixed host.
        return json.load(response)


def _parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def check(repository: str, branch: str, token: str, now: datetime | None = None) -> tuple[bool, str]:
    """Evaluate deployment freshness for the newest commit on ``branch``."""
    now = now or datetime.now(UTC)
    commits = _api_get(f"https://api.github.com/repos/{repository}/commits/{branch}", token)
    sha = commits.get("sha", "")
    committed = commits.get("commit", {}).get("committer", {}).get("date", "")
    if not sha or not committed:
        return False, "could not resolve the newest branch commit"
    age_minutes = (now - _parse_time(committed)).total_seconds() / 60
    runs_payload = _api_get(f"https://api.github.com/repos/{repository}/commits/{sha}/check-runs?per_page=100", token)
    deploy_runs = [
        item for item in runs_payload.get("check_runs", []) if str(item.get("name", "")).startswith(TRIGGER_PREFIX)
    ]
    deploy_runs.sort(key=lambda item: item.get("started_at") or "", reverse=True)
    healthy, reason = evaluate(deploy_runs[0] if deploy_runs else None, age_minutes)
    return healthy, f"{sha[:7]}: {reason}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", default=os.environ.get("GITHUB_REPOSITORY", ""))
    parser.add_argument("--branch", default="main")
    args = parser.parse_args(argv)
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if not token:
        print("GITHUB_TOKEN is required for authenticated check-run reads.", file=sys.stderr)
        return 1
    if "/" not in args.repository:
        print("A valid owner/repository slug is required (GITHUB_REPOSITORY or --repository).", file=sys.stderr)
        return 1
    try:
        healthy, reason = check(args.repository, args.branch, token)
    except (urllib.error.URLError, TimeoutError, KeyError, ValueError) as exc:
        print(f"Deployment freshness check could not complete: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(("PASS: " if healthy else "FAIL: ") + reason)
    return 0 if healthy else 1


if __name__ == "__main__":
    raise SystemExit(main())
