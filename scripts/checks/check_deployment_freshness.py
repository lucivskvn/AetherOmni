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

"""Fail loudly when main commits stop reaching successful deployment builds.

The Cloud Build GitHub App publishes one check-run per deployment build whose
name starts with the trigger name (``AetherOmni-main``). When the pipeline
breaks, every merge still passes its PR checks while production silently falls
behind — the December 2026 outage ran 29 consecutive failed builds over six
days before anyone noticed. This watchdog scans recent main commits, not just
the head: a dead trigger must surface even while fresh merges keep arriving,
because each head-only sample would otherwise hide inside the grace window.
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
# How many recent main commits to scan. Fifteen covers several days of typical
# merge cadence, so a genuine deployment success almost always appears inside
# the window when the pipeline is healthy.
SCAN_DEPTH = 15


def evaluate_commits(samples: list[dict[str, Any]], now: datetime) -> tuple[bool, str]:
    """Decide deployment health across recent main commit samples.

    Each sample is ``{"sha": str, "age_minutes": float, "run": dict | None}``
    ordered newest-first, where ``run`` is the newest deployment-trigger
    check-run for that commit (or None). Returns ``(healthy, explanation)``.

    Semantics: a successful build on commit X covers X and every ancestor.
    Anything newer than the most recent success is overdue once it ages past
    the grace window; commits younger than grace are still baking.
    """
    if not samples:
        return False, "no commits resolved on the scanned branch"

    newest_success_idx = None
    for idx, sample in enumerate(samples):
        run = sample["run"]
        if run and run.get("conclusion") == "success":
            newest_success_idx = idx
            break

    if newest_success_idx is not None:
        uncovered = samples[:newest_success_idx]
    else:
        uncovered = samples

    overdue = [s for s in uncovered if s["age_minutes"] >= GRACE_MINUTES]
    if overdue:
        oldest = overdue[-1]
        if newest_success_idx is None:
            return (
                False,
                f"no successful deployment across the last {len(samples)} main commits; "
                f"{oldest['sha'][:7]} has been undeployed for {oldest['age_minutes']:.0f}m",
            )
        return (
            False,
            f"{len(overdue)} commit(s) newer than the last successful deployment are overdue; "
            f"{oldest['sha'][:7]} has been undeployed for {oldest['age_minutes']:.0f}m",
        )

    head = samples[0]
    head_run = head["run"]
    if head_run and head_run.get("conclusion") in ("failure", "cancelled", "timed_out", "action_required"):
        return (
            False,
            f"newest deployment build concluded '{head_run['conclusion']}' for {head['sha'][:7]}; "
            "the deployment pipeline is broken",
        )
    if newest_success_idx is not None:
        return (
            True,
            f"deployment is current within the grace window (last success at {samples[newest_success_idx]['sha'][:7]})",
        )
    if head["age_minutes"] < GRACE_MINUTES:
        return (
            True,
            f"head commit is only {head['age_minutes']:.0f}m old (grace {GRACE_MINUTES}m); no builds expected yet",
        )
    return (
        False,
        f"no deployment build exists for any of the last {len(samples)} commits; the Cloud Build trigger is not firing",
    )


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


def _newest_deploy_run(check_runs: list[dict[str, Any]]) -> dict[str, Any] | None:
    deploy_runs = [item for item in check_runs if str(item.get("name", "")).startswith(TRIGGER_PREFIX)]
    deploy_runs.sort(key=lambda item: item.get("started_at") or "", reverse=True)
    return deploy_runs[0] if deploy_runs else None


def collect_samples(repository: str, branch: str, token: str, now: datetime) -> list[dict[str, Any]]:
    """Fetch the newest main commits and their deployment check-runs."""
    commits_payload = _api_get(
        f"https://api.github.com/repos/{repository}/commits?sha={branch}&per_page={SCAN_DEPTH}", token
    )
    samples: list[dict[str, Any]] = []
    for entry in commits_payload:
        sha = entry.get("sha", "")
        committed = entry.get("commit", {}).get("committer", {}).get("date", "")
        if not sha or not committed:
            continue
        age_minutes = (now - _parse_time(committed)).total_seconds() / 60
        runs_payload = _api_get(
            f"https://api.github.com/repos/{repository}/commits/{sha}/check-runs?per_page=100", token
        )
        samples.append(
            {
                "sha": sha,
                "age_minutes": age_minutes,
                "run": _newest_deploy_run(runs_payload.get("check_runs", [])),
            }
        )
    return samples


def check(repository: str, branch: str, token: str, now: datetime | None = None) -> tuple[bool, str]:
    """Evaluate deployment freshness across recent commits on ``branch``."""
    now = now or datetime.now(UTC)
    samples = collect_samples(repository, branch, token, now)
    return evaluate_commits(samples, now)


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
