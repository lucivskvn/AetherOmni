"""Tests for SonarCloud Automatic Analysis scope synchronization."""

import json
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.test import SimpleTestCase

from scripts import sync_sonarcloud_scope as scope_sync


class SonarCloudScopeConfigurationTestCase(SimpleTestCase):
    def test_repository_scope_covers_python_and_javascript_tests(self):
        scope = scope_sync.load_scope()
        self.assertEqual(
            scope["sonar.test.inclusions"],
            ["extractor/tests/**/*.py", "core/tests/**/*.py", "static/js/tests/**/*.js"],
        )

    def test_repository_scope_does_not_hide_engineering_sources(self):
        exclusions = scope_sync.load_scope()["sonar.exclusions"]
        for hidden in ("**/migrations/**", ".github/**", "infra/gcp/**", "Dockerfile"):
            self.assertNotIn(hidden, exclusions)
        for generated in ("**/__pycache__/**", "coverage/**", ".venv/**"):
            self.assertIn(generated, exclusions)

    def test_template_duplication_scope_is_single_broad_pattern(self):
        self.assertEqual(scope_sync.load_scope()["sonar.cpd.exclusions"], ["**/templates/**/*.html"])

    def test_project_key_is_repository_project(self):
        self.assertEqual(scope_sync.load_project_key(), "lucivskvn_AetherOmni")

    def test_vscode_binding_uses_sonarcloud_connection(self):
        settings = json.loads((scope_sync.ROOT / ".vscode" / "settings.json").read_text(encoding="utf-8"))
        self.assertEqual(
            settings["sonarlint.connectedMode.project"],
            {"connectionId": "esbpcs", "projectKey": "lucivskvn_AetherOmni"},
        )


class SonarCloudScopeParsingTestCase(SimpleTestCase):
    def test_logical_lines_join_continuations_and_skip_comments(self):
        lines = scope_sync._logical_property_lines(
            "# comment\nsonar.exclusions=\\\n  one,\\\n  two\n\nsonar.cpd.exclusions=x\n"
        )
        self.assertEqual(lines, ["sonar.exclusions=one,two", "sonar.cpd.exclusions=x"])

    def test_load_scope_rejects_missing_keys(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sonar-project.properties"
            path.write_text("sonar.exclusions=x\n", encoding="utf-8")
            with self.assertRaises(scope_sync.ScopeSyncError):
                scope_sync.load_scope(path)

    def test_load_token_prefers_explicit_sonarcloud_environment(self):
        with patch.dict(os.environ, {"SONARCLOUD_TOKEN": "unit-" + "test-token"}, clear=False):
            self.assertEqual(scope_sync.load_token(), "unit-" + "test-token")

    def test_current_scope_reads_multi_value_settings(self):
        payload = {
            "settings": [
                {"key": "sonar.exclusions", "values": ["b", "a"]},
                {"key": "sonar.test.inclusions", "values": ["tests/**/*.py"]},
                {"key": "sonar.cpd.exclusions", "values": ["templates/**/*.html"]},
            ]
        }
        with patch.object(scope_sync, "_request", return_value=payload):
            current = scope_sync.current_scope("project", "token")
        self.assertEqual(current["sonar.exclusions"], ["a", "b"])
        self.assertEqual(current["sonar.test.inclusions"], ["tests/**/*.py"])
