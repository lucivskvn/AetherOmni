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
"""Tests for the documentation-sync enforcement gate."""

from django.test import SimpleTestCase

from scripts.checks.check_docs_sync import evaluate, main


class DocsSyncEvaluateTests(SimpleTestCase):
    def test_no_trigger_files_passes(self) -> None:
        self.assertEqual(evaluate(["extractor/views/view_audit.py", "extractor/tests/test_x.py"]), [])

    def test_trigger_without_docs_fails(self) -> None:
        violations = evaluate(["run_checks.sh", "extractor/views/view_audit.py"])
        self.assertEqual(len(violations), 1)
        self.assertIn("run_checks.sh", violations[0])

    def test_trigger_with_agents_md_passes(self) -> None:
        self.assertEqual(evaluate(["run_checks.sh", "AGENTS.md"]), [])

    def test_trigger_with_scanner_setup_passes(self) -> None:
        self.assertEqual(evaluate([".github/workflows/ci.yml", "docs/scanner_setup.md"]), [])

    def test_check_scripts_trigger(self) -> None:
        self.assertEqual(len(evaluate(["scripts/checks/check_json_parse_hygiene.py"])), 1)

    def test_hooks_and_rules_trigger(self) -> None:
        self.assertEqual(len(evaluate([".githooks/pre-commit"])), 1)
        self.assertEqual(len(evaluate([".agents/rules/py-no-eval.yml"])), 1)

    def test_test_files_do_not_trigger(self) -> None:
        # gate-test fixtures evolve with their gates and are not scanner configuration
        self.assertEqual(evaluate(["extractor/tests/scripts/test_check_docs_sync.py"]), [])

    def test_documentation_files_never_trigger(self) -> None:
        self.assertEqual(evaluate(["docs/gcp_deployment_guide.md", "README.md"]), [])


class DocsSyncMainTests(SimpleTestCase):
    def test_main_pass_and_fail(self) -> None:
        self.assertEqual(main(["extractor/views/view_audit.py"]), 0)
        self.assertEqual(main(["pyproject.toml"]), 1)
