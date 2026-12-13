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

"""
KORDA — Automatic Documentation & Version Updater
==================================================
Computes the canonical application version from live git metadata on every
invocation — no hardcoded numbers, no manual version bumps for patches.

VERSION SCHEME
--------------
  Full version : MAJOR.MINOR.PATCH
  MAJOR.MINOR  : human-controlled; stored in VERSION file (e.g. "1.2")
  PATCH        : Git commit count, so every analyzed commit has a distinct version
  Release tag  : stable semver only; no SHA suffix because Docker/Cloud Run tags
                 reject '+' and we want a predictable deployment image tag.

  Examples:
    1.2.107          — stable release tag
    1.2.107-dirty    — local uncommitted changes

WHAT IS UPDATED
---------------
  README.md              — legacy badge/test-count/score sentinels only.
                           The current README uses dynamic badges and no
                           auto:* sentinels, so this is normally a no-op;
                           kept for repos that still carry the old markers.
  infra/gcp/service.yaml            — RELEASE_VERSION placeholder validated
  infra/gcp/service-worker.yaml     — RELEASE_VERSION placeholder validated

  The version itself is never written into tracked docs (zero-stale-numbers
  policy); consumers read it via --print-version / --print-release.

HOW IT IS TRIGGERED
-------------------
  1. Locally: python scripts/update_docs.py
  2. After run_checks.sh passes (step 7)
  3. GitHub Actions: manual workflow dispatch only (.github/workflows/update_docs.yml)
     — this workflow no longer auto-commits to main to prevent branch churn.
  4. CI and Cloud Build compute RELEASE_VERSION from VERSION + commit count and
     pass it to SonarQube and Cloud Run without rewriting tracked files.

Usage:
    python scripts/update_docs.py [--ci] [--dry-run]
    python scripts/update_docs.py --print-version
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess  # nosec B404
import tempfile
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).parent.parent.resolve()


# ── Version computation ────────────────────────────────────────────────────────


import shutil


def _git(*args: str) -> str:
    """Run a git command and return stripped stdout, or '' on failure."""
    git_bin = shutil.which("git")
    if not git_bin:
        return ""
    try:
        result = subprocess.run(  # nosec B603
            [git_bin, *args],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        return result.stdout.strip()
    except subprocess.SubprocessError, OSError:
        return ""


def get_major_minor() -> str:
    """
    Read MAJOR.MINOR from the VERSION file.
    This is the only part that requires a human decision (API breaks, big features).
    """
    vf = ROOT / "VERSION"
    if vf.exists():
        raw = vf.read_text(encoding="utf-8").strip()
        # Accept "1.2", "1.2.0", "v1.2" — normalize to MAJOR.MINOR
        parts = raw.lstrip("v").split(".")
        if len(parts) >= 2:
            return f"{parts[0]}.{parts[1]}"
        return raw.lstrip("v")
    return "0.1"


def get_commit_count() -> str:
    """Return a monotonically increasing PATCH number for the current commit."""
    env_count = os.getenv("BUILD_NUMBER") or os.getenv("COMMIT_COUNT")
    if env_count and env_count.isdigit():
        return env_count
    return _git("rev-list", "--count", "HEAD") or "0"


def get_short_sha() -> str:
    env_sha = os.getenv("SHORT_SHA") or os.getenv("COMMIT_SHA", "")[:7]
    if env_sha:
        return env_sha
    return _git("rev-parse", "--short", "HEAD") or "unknown"


def get_full_sha() -> str:
    env_sha = os.getenv("COMMIT_SHA")
    if env_sha:
        return env_sha
    return _git("rev-parse", "HEAD") or "unknown"


def get_branch() -> str:
    env_branch = os.getenv("BRANCH_NAME") or os.getenv("GIT_BRANCH")
    if env_branch:
        return env_branch
    return _git("rev-parse", "--abbrev-ref", "HEAD") or "unknown"


def is_dirty() -> bool:
    if os.getenv("CI") or os.getenv("CLOUD_BUILD"):
        return False
    return bool(_git("status", "--porcelain"))


def compute_version() -> dict[str, str | bool]:
    """
    Compute all version artefacts from live git state.

    Returns a dict with:
      major_minor   : "1.2"
      patch         : "107"
      semver        : "1.2.107"          — clean semantic version
      release_ver   : "v1.2.107"         — stable deployment version
      badge_ver     : "v1.2.107"         — clean badge
      sha           : "08e6f35"
      branch        : "current"
      today         : "2026-07-19"
      dirty         : False
    """
    major_minor = get_major_minor()
    patch = get_commit_count()
    sha = get_short_sha()
    branch = get_branch()
    dirty = is_dirty()
    today = datetime.now(UTC).strftime("%Y-%m-%d")

    semver = f"{major_minor}.{patch}"
    dirty_suffix = "-dirty" if dirty else ""
    release_ver = f"v{semver}{dirty_suffix}"
    badge_ver = f"v{semver}"

    return {
        "major_minor": major_minor,
        "patch": patch,
        "semver": semver,
        "release_ver": release_ver,
        "badge_ver": badge_ver,
        "sha": sha,
        "full_sha": get_full_sha(),
        "branch": branch,
        "today": today,
        "dirty": dirty,
    }


# ── Metadata helpers ───────────────────────────────────────────────────────────


def get_test_count() -> str:
    """Read cached test count written by run_checks.sh."""
    cache = ROOT / ".test_count"
    if cache.exists():
        val = cache.read_text(encoding="utf-8").strip()
        if val.isdigit():
            return val
    return ""


def get_health_scores() -> dict[str, str]:
    """Read or compute live desloppify scan scores dynamically."""
    query_file = ROOT / ".desloppify" / "query.json"
    score_file = ROOT / ".desloppify" / "score_cache.json"

    # If query.json is missing, trigger a fast local desloppify scan
    if not query_file.exists() and not score_file.exists():
        try:
            import subprocess  # nosec B404

            subprocess.run(  # nosec B607 B603
                ["desloppify", "scan", "--badge-path", "docs/scorecard.png"],
                cwd=ROOT,
                capture_output=True,
                timeout=30,
                check=False,
            )
        except Exception as exc:
            print(f"[WARN] Dynamic desloppify scan execution warning: {exc}")

    if query_file.exists():
        try:
            import json

            data = json.loads(query_file.read_text(encoding="utf-8"))
            if "objective_score" in data:
                return {
                    "objective": str(round(float(data.get("objective_score", 0)), 1)),
                    "strict": str(round(float(data.get("strict_score", 0)), 1)),
                    "overall": str(round(float(data.get("overall_score", 0)), 1)),
                }
        except OSError, ValueError:
            pass

    if score_file.exists():
        try:
            import json

            data = json.loads(score_file.read_text(encoding="utf-8"))
            return {
                "objective": str(round(float(data.get("objective", 0)), 1)),
                "strict": str(round(float(data.get("strict", 0)), 1)),
            }
        except OSError, ValueError:
            pass

    return {}


# ── Section rewriter ───────────────────────────────────────────────────────────


def _replace_sentinel(text: str, key: str, new_content: str) -> tuple[str, bool]:
    """Replace content between <!-- auto:KEY --> … <!-- /auto:KEY --> sentinels."""
    pattern = re.compile(
        rf"(<!-- auto:{re.escape(key)} -->)(.*?)(<!-- /auto:{re.escape(key)} -->)",
        re.DOTALL,
    )
    replacement = rf"\g<1>\n{new_content}\n\g<3>"
    new_text, count = pattern.subn(replacement, text)
    return new_text, count > 0


# ── README update ──────────────────────────────────────────────────────────────


def update_readme(v: dict, test_count: str, scores: dict) -> bool:
    """Patch README.md. Returns True if the file changed."""
    readme = ROOT / "README.md"
    if not readme.exists():
        print("[WARN] README.md not found, skipping.")
        return False

    original = readme.read_text(encoding="utf-8")
    text = original

    # Badge block — use sentinel if present, else inline patch
    badge_block = (
        "[![DevSecOps CI Pipeline](https://github.com/lucivskvn/AetherOmni/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/lucivskvn/AetherOmni/actions)\n"
        "[![Quality Gate Status](https://sonarcloud.io/api/project_badges/measure?project=lucivskvn_AetherOmni&metric=alert_status)](https://sonarcloud.io/summary/new_code?id=lucivskvn_AetherOmni)\n"
        "[![Security Rating](https://sonarcloud.io/api/project_badges/measure?project=lucivskvn_AetherOmni&metric=security_rating)](https://sonarcloud.io/summary/new_code?id=lucivskvn_AetherOmni)\n"
        "[![Maintainability Rating](https://sonarcloud.io/api/project_badges/measure?project=lucivskvn_AetherOmni&metric=sqale_rating)](https://sonarcloud.io/summary/new_code?id=lucivskvn_AetherOmni)\n"
        "[![Reliability Rating](https://sonarcloud.io/api/project_badges/measure?project=lucivskvn_AetherOmni&metric=reliability_rating)](https://sonarcloud.io/summary/new_code?id=lucivskvn_AetherOmni)\n"
        "[![Vulnerabilities](https://sonarcloud.io/api/project_badges/measure?project=lucivskvn_AetherOmni&metric=vulnerabilities)](https://sonarcloud.io/summary/new_code?id=lucivskvn_AetherOmni)\n"
        "[![Bugs](https://sonarcloud.io/api/project_badges/measure?project=lucivskvn_AetherOmni&metric=bugs)](https://sonarcloud.io/summary/new_code?id=lucivskvn_AetherOmni)\n"
        "[![Code Smells](https://sonarcloud.io/api/project_badges/measure?project=lucivskvn_AetherOmni&metric=code_smells)](https://sonarcloud.io/summary/new_code?id=lucivskvn_AetherOmni)\n"
        "[![Duplicated Lines](https://sonarcloud.io/api/project_badges/measure?project=lucivskvn_AetherOmni&metric=duplicated_lines_density)](https://sonarcloud.io/summary/new_code?id=lucivskvn_AetherOmni)\n"
        "[![Lines of Code](https://sonarcloud.io/api/project_badges/measure?project=lucivskvn_AetherOmni&metric=ncloc)](https://sonarcloud.io/summary/new_code?id=lucivskvn_AetherOmni)\n"
        "[![License](https://img.shields.io/badge/License-AGPL--3.0-blue.svg)](LICENSE)"
    )

    text, replaced = _replace_sentinel(text, "badges", badge_block)
    if not replaced:
        lines = []
        for line in text.splitlines(keepends=True):
            if "[![Version](https://img.shields.io/badge/version-" in line:
                line = ""
            elif "[![Last Updated](https://img.shields.io/badge/last%20updated-" in line:
                line = (
                    f"[![Last Updated](https://img.shields.io/badge/last%20updated-"
                    f"{v['today'].replace('-', '--')}-green.svg)](#)\n"
                )
            elif "[![Commit](https://img.shields.io/badge/commit-" in line:
                line = ""
            lines.append(line)
        text = "".join(lines)

    # Test count
    if test_count:
        text = re.sub(
            r"(Executes\s+)\d+(\s+comprehensive unit tests)",
            rf"\g<1>{test_count}\g<2>",
            text,
        )

    # Desloppify scores — badge is now the dynamic scorecard.png image; no shields.io URL to patch.
    # The scorecard.png is regenerated by `desloppify scan --badge-path docs/scorecard.png` and committed separately.
    # We still update any inline score text references if they exist in the README.
    if scores.get("objective"):
        text = re.sub(
            r"(Current Objective/Mechanical Score:\s+\*\*)[\d.]+?(/100\*\*)",
            rf"\g<1>{scores['objective']}\g<2>",
            text,
        )
    if scores.get("strict"):
        text = re.sub(
            r"(Current Strict Code Health Score:\s+\*\*)[\d.]+?(/100\*\*)",
            rf"\g<1>{scores['strict']}\g<2>",
            text,
        )

    if text == original:
        print("[INFO] README.md — no changes needed.")
        return False

    _atomic_write_text(readme, text)
    print(f"[OK]   README.md — {v['badge_ver']} | {v['today']} | sha:{v['sha']}")
    return True


def _atomic_write_text(path: Path, text: str) -> None:
    """Write via temp file + os.replace so a crash cannot truncate the target."""
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=path.name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as tmp:
            tmp.write(text)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


# ── service.yaml / service-worker.yaml update ─────────────────────────────────


def update_service_yamls(_v: dict) -> bool:
    """
    Validate that service YAMLs contain the dynamic ${RELEASE_VERSION} placeholder.

    RELEASE_VERSION is intentionally NOT written here — it is computed at deploy
    time by cloudbuild.yaml (Step 0) from the VERSION file + git commit count +
    $SHORT_SHA, then injected via --set-env-vars.  This keeps the service YAML
    files as clean templates (like ${GCP_REGION}, ${GCP_PROJECT_ID}) with no
    hardcoded build metadata that would create churn on every local run.

    See: infra/gcp/cloudbuild.yaml — Step 0 (compute-version)
    """
    placeholder = "${RELEASE_VERSION}"
    for fname in ("infra/gcp/service.yaml", "infra/gcp/service-worker.yaml"):
        f = ROOT / fname
        if not f.exists():
            continue
        content = f.read_text(encoding="utf-8")
        if placeholder in content:
            print(f"[INFO] {fname} — RELEASE_VERSION uses dynamic placeholder (resolved by CloudBuild)")
        else:
            # Placeholder was replaced — restore it so the file stays a clean template
            fixed = re.sub(
                r'(- name: RELEASE_VERSION\s+value:\s+")[^"]*(")',
                rf"\g<1>{placeholder}\g<2>",
                content,
                flags=re.MULTILINE,
            )
            if fixed != content:
                _atomic_write_text(f, fixed)
                print(f"[OK]   {fname} — restored {placeholder} dynamic placeholder")
            else:
                print(f"[WARN] {fname} — RELEASE_VERSION entry not found; manual check needed")
    return False  # service YAMLs are never "changed" by this updater


# ── Entry point ────────────────────────────────────────────────────────────────


def main() -> None:
    parser = argparse.ArgumentParser(description="KORDA auto documentation updater.")
    parser.add_argument("--ci", action="store_true", help="CI mode: compact output.")
    parser.add_argument("--dry-run", action="store_true", help="Show changes without writing.")
    parser.add_argument("--print-version", action="store_true", help="Print semver only (machine-readable) and exit.")
    parser.add_argument("--print-release", action="store_true", help="Print stable release_ver (v1.2.107) and exit.")
    args = parser.parse_args()

    v = compute_version()

    if args.print_version:
        print(v["semver"])
        return

    if args.print_release:
        print(v["release_ver"])
        return

    print("KORDA Doc Updater")
    print(f"  Semver        : {v['semver']}")
    print(f"  Release ver   : {v['release_ver']}")
    print(f"  Branch        : {v['branch']}")
    print(f"  Commit        : {v['sha']} (total: {v['patch']})")
    print(f"  Date          : {v['today']}")
    print(f"  Dirty         : {v['dirty']}")

    test_count = get_test_count()
    scores = get_health_scores()
    if test_count:
        print(f"  Test count    : {test_count}")
    if scores:
        print(f"  Health scores : {scores}")
    print()

    if args.dry_run:
        print("[DRY RUN] No files will be written.")
        return

    changed = []
    if update_readme(v, test_count, scores):
        changed.append("README.md")
    update_service_yamls(v)
    if args.ci:
        print(f"\nChanged: {', '.join(changed) if changed else 'none'}")


if __name__ == "__main__":
    main()
