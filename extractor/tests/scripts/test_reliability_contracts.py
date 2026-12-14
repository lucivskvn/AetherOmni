"""Tests for scripts/checks/check_reliability_contracts.py — the deployment-safety gate.

The checker asserts substring contracts over repository files. These tests
verify the gate passes on the real tree, fails closed on missing files, and
reports the specific contract that was violated.
"""

import contextlib
import io
from pathlib import Path
from unittest.mock import patch

from django.test import SimpleTestCase

from scripts.checks import check_reliability_contracts as contracts


class RequireHelperTestCase(SimpleTestCase):
    def test_require_passes_when_all_values_present(self):
        errors = []
        contracts._require(errors, "alpha beta gamma", ("alpha", "gamma"), "should not fire")
        self.assertEqual(errors, [])

    def test_require_fails_when_any_value_missing(self):
        errors = []
        contracts._require(errors, "alpha beta", ("alpha", "missing"), "contract broken")
        self.assertEqual(errors, ["contract broken"])


class ReliabilityContractsMainTestCase(SimpleTestCase):
    def _run_main(self):
        stderr = io.StringIO()
        stdout = io.StringIO()
        with (
            contextlib.redirect_stderr(stderr),
            contextlib.redirect_stdout(stdout),
        ):
            rc = contracts.main()
        return rc, stderr.getvalue(), stdout.getvalue()

    def test_main_passes_on_real_repository(self):
        rc, stderr, stdout = self._run_main()
        self.assertEqual(rc, 0, f"reliability contracts failed: {stderr}")
        self.assertIn("Reliability contracts", stdout)

    def test_main_fails_closed_on_missing_file(self):
        def boom(relative_path):
            raise FileNotFoundError(f"missing: {relative_path}")

        with patch.object(contracts, "_read", side_effect=boom):
            rc, stderr, _ = self._run_main()
        self.assertEqual(rc, 1)
        self.assertIn("FAILED", stderr)

    def test_main_reports_violated_contract(self):
        real_read = contracts._read
        view_dir = Path(contracts.ROOT) / "extractor" / "views"
        view_paths = {str(path.relative_to(contracts.ROOT)) for path in view_dir.glob("*.py")} | {"extractor/views.py"}

        def doctored_read(relative_path):
            if relative_path in view_paths:
                return ""
            return real_read(relative_path)

        with patch.object(contracts, "_read", side_effect=doctored_read):
            rc, stderr, _ = self._run_main()

        self.assertEqual(rc, 1)
        self.assertIn("Bulk document deletion must invoke task cancellation", stderr)
        self.assertIn("Supabase Auth must forward CAPTCHA", stderr)

    def test_dedup_global_fallback_rejected(self):
        # The dedup section partitions views source; blanking view files must
        # also surface the missing-anchor error rather than silently passing.
        real_read = contracts._read

        def doctored_read(relative_path):
            if relative_path.startswith("extractor/view") or relative_path == "extractor/views.py":
                return ""
            return real_read(relative_path)

        with patch.object(contracts, "_read", side_effect=doctored_read):
            rc, stderr, _ = self._run_main()
        self.assertEqual(rc, 1)
        self.assertIn("Tenant deduplication source anchors are missing", stderr)


class InfraContractsTestCase(SimpleTestCase):
    def test_worker_memory_floor_enforced(self):
        errors = []
        contracts._check_infra_contracts(
            errors,
            "memory: 1024Mi",
            "memory: 512Mi",
            "--memory=1Gi --memory=2Gi --no-allow-unauthenticated DATABASE_URL=SUPABASE_DATABASE_URL:latest",
            "",
            "sonar.sources=.\nsonar.tests=extractor/tests,core/tests,static/js/tests\nsonar.python.version=3.14",
        )
        self.assertTrue(any("Worker Cloud Run manifest" in e for e in errors))

    def test_latest_tag_rejected(self):
        errors = []
        contracts._check_infra_contracts(
            errors,
            "memory: 1024Mi\nimage: foo:latest",
            "memory: 1024Mi",
            "--memory=1Gi --memory=2Gi --no-allow-unauthenticated DATABASE_URL=SUPABASE_DATABASE_URL:latest",
            "",
            "sonar.sources=.\nsonar.tests=extractor/tests,core/tests,static/js/tests\nsonar.python.version=3.14",
        )
        self.assertTrue(any(":latest" in e for e in errors))

    def test_turnstile_secret_rejected_in_django_deployment_surfaces(self):
        errors = []
        contracts._check_infra_contracts(
            errors,
            "memory: 1024Mi\nCF_TURNSTILE_SECRET_KEY",
            "memory: 1024Mi",
            "--memory=1Gi --memory=2Gi --no-allow-unauthenticated DATABASE_URL=SUPABASE_DATABASE_URL:latest TRUSTED_PROXY_CIDRS=",
            "",
            "sonar.sources=.\nsonar.tests=extractor/tests,core/tests,static/js/tests\nsonar.python.version=3.14",
        )
        self.assertTrue(any("tokens are single-use" in error for error in errors))

    def test_automatic_analysis_rejects_wildcard_scope_properties(self):
        errors = []
        contracts._check_infra_contracts(
            errors,
            "memory: 1024Mi",
            "memory: 1024Mi",
            "--memory=1Gi --memory=2Gi --no-allow-unauthenticated DATABASE_URL=SUPABASE_DATABASE_URL:latest",
            "",
            "sonar.sources=.\nsonar.tests=extractor/tests,core/tests,static/js/tests\nsonar.test.inclusions=extractor/tests/**/*.py\nsonar.python.version=3.14",
        )
        self.assertTrue(any("Automatic Analysis wildcard scope" in error for error in errors))
