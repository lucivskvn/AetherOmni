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
"""Tests for the deploy-freshness guard logic."""

from unittest import mock

from django.test import SimpleTestCase

from scripts.ops import assert_deploy_freshness as guard


def _build_row(build_id: str, trigger: str, created: str, sha: str) -> dict:
    return {
        "id": build_id,
        "buildTriggerId": trigger,
        "createTime": created,
        "substitutions": {"COMMIT_SHA": sha},
    }


OWN = {"trigger_id": "trig-1", "create_time": "2026-12-15T10:00:00Z", "commit_sha": "aaa111"}


class NewerConflictDetectionTests(SimpleTestCase):
    def test_no_builds_means_no_conflict(self) -> None:
        self.assertEqual(guard.find_newer_conflicting_builds(OWN, []), [])

    def test_older_different_commit_is_not_a_conflict(self) -> None:
        rows = [_build_row("b1", "trig-1", "2026-12-15T09:00:00Z", "bbb222")]
        self.assertEqual(guard.find_newer_conflicting_builds(OWN, rows), [])

    def test_newer_different_commit_is_a_conflict(self) -> None:
        rows = [_build_row("b2", "trig-1", "2026-12-15T10:30:00Z", "bbb222")]
        conflicts = guard.find_newer_conflicting_builds(OWN, rows)
        self.assertEqual(len(conflicts), 1)

    def test_newer_same_commit_is_not_a_conflict(self) -> None:
        # same-commit rebuilds carry identical content; either may deploy
        rows = [_build_row("b3", "trig-1", "2026-12-15T10:30:00Z", "aaa111")]
        self.assertEqual(guard.find_newer_conflicting_builds(OWN, rows), [])

    def test_other_triggers_are_ignored(self) -> None:
        rows = [_build_row("b4", "trig-OTHER", "2026-12-15T11:00:00Z", "zzz999")]
        self.assertEqual(guard.find_newer_conflicting_builds(OWN, rows), [])

    def test_triggerless_manual_builds_conflict(self) -> None:
        # manual gcloud builds submit runs deploy the same services and race the train
        rows = [_build_row("b6", "", "2026-12-15T11:00:00Z", "zzz999")]
        self.assertEqual(len(guard.find_newer_conflicting_builds(OWN, rows)), 1)
        rows_missing = [{"id": "b7", "createTime": "2026-12-15T11:00:00Z", "substitutions": {"COMMIT_SHA": "zzz999"}}]
        self.assertEqual(len(guard.find_newer_conflicting_builds(OWN, rows_missing)), 1)

    def test_missing_own_create_time_fails_closed(self) -> None:
        broken = {"trigger_id": "trig-1", "create_time": "", "commit_sha": "aaa111"}
        with self.assertRaises(RuntimeError):
            guard.find_newer_conflicting_builds(broken, [])

    def test_fractional_second_ordering(self) -> None:
        rows = [_build_row("b5", "trig-1", "2026-12-15T10:00:00.500Z", "bbb222")]
        self.assertEqual(len(guard.find_newer_conflicting_builds(OWN, rows)), 1)


class MainFlowTests(SimpleTestCase):
    def _run_main(self, builds: list[dict], env_bypass: bool = False) -> int:
        own = {
            "trigger_id": "trig-1",
            "create_time": "2026-12-15T10:00:00Z",
            "commit_sha": "aaa111",
        }
        argv = ["prog", "--project", "p", "--build-id", "x"]
        env = {"ALLOW_STALE_DEPLOY": "true"} if env_bypass else {}
        with (
            mock.patch.object(guard.sys, "argv", argv),
            mock.patch.object(guard, "describe_own_build", return_value=own),
            mock.patch.object(guard, "list_newer_builds", return_value=builds),
            mock.patch.dict(guard.os.environ, env, clear=False),
        ):
            return guard.main()

    def test_conflict_aborts_deploy(self) -> None:
        rows = [_build_row("b2", "trig-1", "2026-12-15T10:30:00Z", "bbb222")]
        self.assertEqual(self._run_main(rows), 1)

    def test_clean_passes(self) -> None:
        self.assertEqual(self._run_main([]), 0)

    def test_operator_bypass_passes_despite_conflict(self) -> None:
        rows = [_build_row("b2", "trig-1", "2026-12-15T10:30:00Z", "bbb222")]
        self.assertEqual(self._run_main(rows, env_bypass=True), 0)

    def test_metadata_failure_fails_closed(self) -> None:
        argv = ["prog", "--project", "p", "--build-id", "x"]
        with (
            mock.patch.object(guard.sys, "argv", argv),
            mock.patch.object(guard, "describe_own_build", side_effect=RuntimeError("api down")),
            mock.patch.dict(guard.os.environ, {}, clear=True),
        ):
            self.assertEqual(guard.main(), 1)
