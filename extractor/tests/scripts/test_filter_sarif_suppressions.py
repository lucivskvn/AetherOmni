import json
import tempfile
from pathlib import Path

from django.test import SimpleTestCase

from scripts import filter_sarif_suppressions as sarif_filter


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
        with tempfile.TemporaryDirectory() as tmpdir:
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
                                    "message": {"text": "Syntax error at line extractor/currency.py:197:\n `x`"},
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

        self.assertEqual(sarif_filter.python_syntax_error_paths(payload), ["extractor/currency.py"])

    def test_main_fails_when_python_source_cannot_be_parsed(self):
        with tempfile.TemporaryDirectory() as tmpdir:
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

    def test_main_rejects_malformed_json(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            sarif_path = Path(tmpdir) / "semgrep.sarif"
            sarif_path.write_text("not json", encoding="utf-8")

            self.assertEqual(sarif_filter.main([str(sarif_path)]), 1)
