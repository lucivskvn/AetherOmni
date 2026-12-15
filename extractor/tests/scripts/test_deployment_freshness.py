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

from django.test import TestCase

from scripts.ops.check_deployment_freshness import evaluate


class DeploymentFreshnessTests(TestCase):
    def test_successful_build_is_healthy(self):
        healthy, _ = evaluate({"conclusion": "success", "status": "completed", "name": "AetherOmni-main (x)"}, 30)
        self.assertTrue(healthy)

    def test_failed_build_is_unhealthy_regardless_of_age(self):
        healthy, reason = evaluate({"conclusion": "failure", "status": "completed", "name": "AetherOmni-main (x)"}, 10)
        self.assertFalse(healthy)
        self.assertIn("failure", reason)

    def test_missing_build_inside_grace_is_tolerated(self):
        healthy, _ = evaluate(None, 30)
        self.assertTrue(healthy)

    def test_missing_build_beyond_grace_fails(self):
        healthy, reason = evaluate(None, 300)
        self.assertFalse(healthy)
        self.assertIn("trigger is not firing", reason)

    def test_in_progress_build_inside_grace_is_tolerated(self):
        healthy, _ = evaluate({"conclusion": None, "status": "in_progress", "name": "AetherOmni-main (x)"}, 60)
        self.assertTrue(healthy)

    def test_stuck_build_beyond_grace_fails(self):
        healthy, reason = evaluate({"conclusion": None, "status": "queued", "name": "AetherOmni-main (x)"}, 400)
        self.assertFalse(healthy)
        self.assertIn("stuck", reason)

    def test_timed_out_build_is_unhealthy(self):
        healthy, _ = evaluate({"conclusion": "timed_out", "status": "completed", "name": "AetherOmni-main (x)"}, 20)
        self.assertFalse(healthy)

    def test_neutral_is_unexpected_and_fails_closed(self):
        # Neutral has no meaning for deployment builds; fail closed rather than drift.
        healthy, _ = evaluate({"conclusion": "neutral", "status": "completed", "name": "AetherOmni-main (x)"}, 20)
        self.assertFalse(healthy)
