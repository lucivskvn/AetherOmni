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
"""Deploy-freshness guard for production mutations (OPS-DEPLOY-01).

Rapid merge trains overlap Cloud Build executions, and Cloud Run deploys are
last-writer-wins: an older commit's build finishing after a newer commit's
build silently regresses production even though every individual build is
green and self-consistently verified. Before the first production mutation,
this guard aborts the build when a *newer* build of the same trigger exists
with a different commit — the newest commit's build is the only one allowed
to deploy.

Edge decisions:
- Same-commit rebuilds never abort each other (identical content either way).
- A failed newer build means production stays put until a green build of a
  newer-or-equal commit exists — deliberately fail-closed, matching the
  pipeline's existing posture.
- Intentional rollback deployments of an older commit set
  ``ALLOW_STALE_DEPLOY=true`` in the triggering substitution/environment as
  the documented operator escape hatch.
- The guard itself fails closed: when build metadata cannot be read, the
  mutation does not proceed on unverifiable ordering.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess  # nosec B404 -- gcloud CLI invocation is required for build metadata
import sys
from datetime import UTC, datetime


def _run_gcloud(args: list[str]) -> str:
    result = subprocess.run(  # NOSONAR pythonsecurity:S8705 -- allowlisted args, no shell, values are Cloud Build platform env  # nosec B603 B607
        ["gcloud", *args],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or f"gcloud exited {result.returncode}")
    return result.stdout


def describe_own_build(project: str, build_id: str) -> dict:
    output = _run_gcloud(["builds", "describe", build_id, "--project", project, "--format=json"])
    data = json.loads(output)
    return {
        "trigger_id": data.get("buildTriggerId") or "",
        "create_time": data.get("createTime") or "",
        "commit_sha": (data.get("substitutions") or {}).get("COMMIT_SHA") or "",
    }


def list_newer_builds(project: str, create_time: str, limit: int = 100) -> list[dict]:
    # Server-side time filtering is load-bearing for correctness: client-side
    # truncation can never hide a conflicting newer build behind unrelated or
    # same-window builds. The limit is only a payload safety bound — reaching
    # it means 100+ overlapping newer builds, in which case conflicts are
    # virtually certain to already be present in the window.
    output = _run_gcloud(
        [
            "builds",
            "list",
            "--project",
            project,
            f"--filter=create_time>'{create_time}'",
            f"--limit={limit}",
            "--sort-by=~create_time",
            "--format=json",
        ]
    )
    rows = json.loads(output) or []
    return rows if isinstance(rows, list) else []


def _parse_rfc3339(value: str) -> datetime:
    normalized = value.replace("Z", "+00:00")
    parsed = datetime.fromisoformat(normalized)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def find_newer_conflicting_builds(own: dict, builds: list[dict]) -> list[str]:
    if not own["create_time"]:
        raise RuntimeError("own build metadata has no createTime")
    own_time = _parse_rfc3339(own["create_time"])
    conflicts: list[str] = []
    for row in builds:
        row_trigger = row.get("buildTriggerId") or ""
        # Manual `gcloud builds submit` runs carry no trigger id; they deploy
        # the same services and must count as conflicts (operator-initiated
        # production builds racing the train are a documented incident-era
        # pattern). Builds of *other* triggers are out of scope by design:
        # the trigger fires only on ^main$ pushes, so same-trigger rows are
        # exactly the production deploy lineage.
        if row_trigger not in {own["trigger_id"], ""}:
            continue
        row_time_raw = row.get("createTime") or ""
        if not row_time_raw:
            continue
        row_sha = (row.get("substitutions") or {}).get("COMMIT_SHA") or ""
        if row_sha == own["commit_sha"]:
            continue
        if _parse_rfc3339(row_time_raw) > own_time:
            conflicts.append(f"{row.get('id', '?')[:12]} (commit {row_sha[:9]}, created {row_time_raw})")
    return conflicts


def main() -> int:
    parser = argparse.ArgumentParser(description="Abort stale production deploys in overlapping merge trains.")
    parser.add_argument("--project", required=True)
    parser.add_argument("--build-id", required=True)
    args = parser.parse_args()

    if os.environ.get("ALLOW_STALE_DEPLOY", "").lower() == "true":
        print("[DeployFreshness] bypassed by operator (ALLOW_STALE_DEPLOY=true) — intentional rollback path.")
        return 0

    try:
        own = describe_own_build(args.project, args.build_id)
        if not own["create_time"]:
            raise RuntimeError("own build metadata has no createTime")
        builds = list_newer_builds(args.project, own["create_time"])
        conflicts = find_newer_conflicting_builds(own, builds)
    except (RuntimeError, KeyError, ValueError) as exc:
        print(
            f"[DeployFreshness] FAIL CLOSED: cannot verify build ordering ({exc}); not mutating production.",
            file=sys.stderr,
        )
        return 1

    if conflicts:
        print("[DeployFreshness] STALE DEPLOY ABORTED: newer build(s) for this trigger exist:", file=sys.stderr)
        for conflict in conflicts:
            print(f"  - {conflict}", file=sys.stderr)
        print(
            "Production stays on the newest commit's build; redeploy intentionally with ALLOW_STALE_DEPLOY=true.",
            file=sys.stderr,
        )
        return 1
    print("[DeployFreshness] this build is the newest for its trigger — production mutation may proceed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
