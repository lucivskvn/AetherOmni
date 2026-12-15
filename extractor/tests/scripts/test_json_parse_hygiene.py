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
"""Tests for the JSON parse hygiene gate."""

from django.test import SimpleTestCase

from scripts.checks import check_json_parse_hygiene as hygiene


class DirectParseDetectionTests(SimpleTestCase):
    def test_detects_json_loads_calls(self) -> None:
        source = "import json\njson.loads(payload)\n"
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "mod.py"
            path.write_text(source, encoding="utf-8")
            self.assertEqual(hygiene._direct_parse_call_lines(path), [2])

    def test_detects_bare_imported_loads(self) -> None:
        source = "from json import loads\nloads(payload)\n"
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "mod.py"
            path.write_text(source, encoding="utf-8")
            self.assertEqual(hygiene._direct_parse_call_lines(path), [2])

    def test_ignores_non_json_calls(self) -> None:
        source = "import json\njson.dumps(payload)\nyaml.load(text)\n"
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "mod.py"
            path.write_text(source, encoding="utf-8")
            self.assertEqual(hygiene._direct_parse_call_lines(path), [])

    def test_inventory_covers_every_observed_repo_file(self) -> None:
        # The live repository must pass: every direct parse site is either
        # budget-guarded or carries a justification in the inventory.
        self.assertEqual(hygiene.main(), 0)


class LoadWithinBudgetBehaviorTests(SimpleTestCase):
    def test_over_depth_payload_raises_decode_error(self) -> None:
        # The exact incident-class regression: deeply nested input must surface
        # as the already-caught JSONDecodeError, never as uncaught RecursionError.
        import json

        from extractor.json_security import loads_json_within_budget

        deep = "[" * 200 + "]" * 200
        with self.assertRaises(json.JSONDecodeError):
            loads_json_within_budget(deep)

    def test_attacker_shaped_llm_output_is_contained(self) -> None:
        import json

        from extractor.json_security import loads_json_within_budget

        deep_object = '{"a":' * 100 + "1" + "}" * 100
        with self.assertRaises(json.JSONDecodeError):
            loads_json_within_budget(deep_object)

    def test_normal_depth_payloads_parse(self) -> None:
        from extractor.json_security import loads_json_within_budget

        self.assertEqual(loads_json_within_budget('{"k": [1, {"n": 2}]}'), {"k": [1, {"n": 2}]})
