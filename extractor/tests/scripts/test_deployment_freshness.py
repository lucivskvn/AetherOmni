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

"""Tests for the deployment freshness watchdog verdict logic."""

from datetime import UTC, datetime

from django.test import TestCase

from scripts.checks.check_deployment_freshness import evaluate_commits

NOW = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)


def _no_build(sha: str, age_minutes: float) -> dict:
    return {"sha": sha, "age_minutes": age_minutes, "run": None}


def _success(sha: str, age_minutes: float) -> dict:
    return {
        "sha": sha,
        "age_minutes": age_minutes,
        "run": {"conclusion": "success", "status": "completed", "name": "AetherOmni-main (x)"},
    }


def _failure(sha: str, age_minutes: float) -> dict:
    return {
        "sha": sha,
        "age_minutes": age_minutes,
        "run": {"conclusion": "failure", "status": "completed", "name": "AetherOmni-main (x)"},
    }


def _building(sha: str, age_minutes: float) -> dict:
    return {
        "sha": sha,
        "age_minutes": age_minutes,
        "run": {"conclusion": None, "status": "in_progress", "name": "AetherOmni-main (x)"},
    }


class DeploymentFreshnessTests(TestCase):
    def test_head_success_is_healthy(self):
        healthy, _ = evaluate_commits([_success("aaaaaaa", 30), _success("bbbbbbb", 200)], NOW)
        self.assertTrue(healthy)

    def test_outage_no_success_anywhere_fails(self):
        samples = [_failure("aaaaaaa", 60)] + [_failure(f"c{i:06x}", 200 + i * 60) for i in range(5)]
        healthy, reason = evaluate_commits(samples, NOW)
        self.assertFalse(healthy)
        self.assertIn("no successful deployment", reason)

    def test_dead_trigger_detected_despite_continuous_merges(self):
        # CodeRabbit scenario: trigger dead while merges keep landing. The head is
        # young, but the oldest uncovered commit crossing grace must still fail.
        samples = [_no_build("aaaaaaa", 30), _no_build("bbbbbbb", 90), _no_build("ccccccc", 180)]
        healthy, reason = evaluate_commits(samples, NOW)
        self.assertFalse(healthy)
        self.assertIn("undeployed", reason)

    def test_dead_trigger_inside_grace_is_tolerated(self):
        samples = [_no_build("aaaaaaa", 30), _no_build("bbbbbbb", 90)]
        healthy, _ = evaluate_commits(samples, NOW)
        self.assertTrue(healthy)

    def test_fresh_head_with_prior_success_is_healthy(self):
        samples = [_building("aaaaaaa", 30), _success("bbbbbbb", 200)]
        healthy, reason = evaluate_commits(samples, NOW)
        self.assertTrue(healthy)
        self.assertIn("grace", reason)

    def test_overdue_head_after_last_success_fails(self):
        samples = [_building("aaaaaaa", 300), _success("bbbbbbb", 500)]
        healthy, reason = evaluate_commits(samples, NOW)
        self.assertFalse(healthy)
        self.assertIn("overdue", reason)

    def test_superseded_commit_covered_by_newer_success(self):
        # Commit A's build was cancelled when B landed; B's success covers both.
        cancelled = {
            "sha": "bbbbbbb",
            "age_minutes": 200,
            "run": {"conclusion": "cancelled", "status": "completed", "name": "AetherOmni-main (x)"},
        }
        healthy, _ = evaluate_commits([_success("aaaaaaa", 100), cancelled], NOW)
        self.assertTrue(healthy)

    def test_head_failure_fails_fast_even_when_young(self):
        samples = [_failure("aaaaaaa", 10), _success("bbbbbbb", 300)]
        healthy, reason = evaluate_commits(samples, NOW)
        self.assertFalse(healthy)
        self.assertIn("broken", reason)

    def test_empty_samples_fail_closed(self):
        healthy, _ = evaluate_commits([], NOW)
        self.assertFalse(healthy)
