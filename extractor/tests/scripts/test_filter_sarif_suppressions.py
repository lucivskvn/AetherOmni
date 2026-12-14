import json
import tempfile
from pathlib import Path

from django.test import SimpleTestCase

from scripts.checks import filter_sarif_suppressions as sarif_filter


class FilterSarifSuppressionsTests(SimpleTestCase):
    def test_removes_only_suppressed_results(self):
        payload = {
            "runs": [
                {
                    "results": [
                        {"ruleId": "active", "message": {"text": "active"}},
                        {"ruleId": "suppressed", "suppressions": [{"kind": "inSource"}]},
                        {"ruleId": "external-suppression", "suppressions": [{"kind": "external"}]},
                        {"ruleId": "empty-suppression-list", "suppressions": []},
                    ]
                }
            ]
        }

        filtered, removed = sarif_filter.filter_suppressed_results(payload)

        self.assertEqual(removed, 1)
        results = filtered["runs"][0]["results"]
        self.assertEqual(
            [result["ruleId"] for result in results], ["active", "external-suppression", "empty-suppression-list"]
        )

    def test_rejects_non_list_results(self):
        with self.assertRaises(sarif_filter.SarifFilterError):
            sarif_filter.filter_suppressed_results({"runs": [{"results": {}}]})

    def test_main_filters_in_place_atomically(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as tmpdir:
            sarif_path = Path(tmpdir) / "semgrep.sarif"
            sarif_path.write_text(
                json.dumps({"runs": [{"results": [{"ruleId": "x", "suppressions": [{"kind": "inSource"}]}]}]}),
                encoding="utf-8",
            )

            rc = sarif_filter.main([str(sarif_path)])

            self.assertEqual(rc, 0)
            written = json.loads(sarif_path.read_text(encoding="utf-8"))
            self.assertEqual(written["runs"][0]["results"], [])
            self.assertEqual(list(Path(tmpdir).glob("*.tmp")), [])

    def test_python_syntax_error_paths_ignores_template_noise(self):
        payload = {
            "runs": [
                {
                    "invocations": [
                        {
                            "toolExecutionNotifications": [
                                {
                                    "descriptor": {"id": "Syntax error"},
                                    "message": {
                                        "text": "Syntax error at line extractor/views/view_currency.py:197:\n `x`"
                                    },
                                },
                                {
                                    "descriptor": {"id": "Syntax error"},
                                    "message": {"text": "Syntax error at line templates/base.html:1:\n `x`"},
                                },
                            ]
                        }
                    ]
                }
            ]
        }

        self.assertEqual(sarif_filter.python_syntax_error_paths(payload), ["extractor/views/view_currency.py"])

    def test_main_fails_when_python_source_cannot_be_parsed(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as tmpdir:
            sarif_path = Path(tmpdir) / "semgrep.sarif"
            sarif_path.write_text(
                json.dumps(
                    {
                        "runs": [
                            {
                                "results": [],
                                "invocations": [
                                    {
                                        "toolExecutionNotifications": [
                                            {
                                                "descriptor": {"id": "Syntax error"},
                                                "message": {
                                                    "text": "Syntax error at line extractor/views/view_auth.py:130:\n `x`"
                                                },
                                            }
                                        ]
                                    }
                                ],
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )

            self.assertEqual(sarif_filter.main([str(sarif_path)]), 1)

    def test_main_accepts_system_temp_semgrep_path(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            sarif_path = Path(tmpdir) / "semgrep.sarif"
            sarif_path.write_text(json.dumps({"runs": []}), encoding="utf-8")

            self.assertEqual(sarif_filter.main([str(sarif_path)]), 0)

    def test_main_rejects_input_outside_allowed_roots(self):
        with tempfile.TemporaryDirectory(dir=Path.home()) as outside:
            sarif_path = Path(outside) / "semgrep.sarif"
            sarif_path.write_text(json.dumps({"runs": []}), encoding="utf-8")

            self.assertEqual(sarif_filter.main([str(sarif_path)]), 1)

    def test_main_rejects_nonstandard_sarif_filename(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            sarif_path = Path(tmpdir) / "filtered.sarif"
            sarif_path.write_text(json.dumps({"runs": []}), encoding="utf-8")

            self.assertEqual(sarif_filter.main([str(sarif_path)]), 1)

    def test_main_rejects_output_outside_allowed_roots(self):
        with tempfile.TemporaryDirectory() as inside, tempfile.TemporaryDirectory(dir=Path.home()) as outside:
            input_path = Path(inside) / "semgrep.sarif"
            output_path = Path(outside) / "semgrep.sarif"
            input_path.write_text(json.dumps({"runs": []}), encoding="utf-8")

            self.assertEqual(sarif_filter.main([str(input_path), str(output_path)]), 1)
            self.assertFalse(output_path.exists())

    def test_main_rejects_symlink_escape(self):
        with tempfile.TemporaryDirectory() as inside, tempfile.TemporaryDirectory(dir=Path.home()) as outside:
            outside_path = Path(outside) / "semgrep.sarif"
            outside_path.write_text(json.dumps({"runs": []}), encoding="utf-8")
            link_path = Path(inside) / "semgrep.sarif"
            link_path.symlink_to(outside_path)

            self.assertEqual(sarif_filter.main([str(link_path)]), 1)

    def test_main_rejects_malformed_json(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as tmpdir:
            sarif_path = Path(tmpdir) / "semgrep.sarif"
            sarif_path.write_text("not json", encoding="utf-8")

            self.assertEqual(sarif_filter.main([str(sarif_path)]), 1)
