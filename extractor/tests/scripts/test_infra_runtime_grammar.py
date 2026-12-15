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
"""Tests for the infra runtime-grammar conformance check."""

import tempfile
from pathlib import Path
from unittest import mock

from django.test import SimpleTestCase

from scripts.checks import check_infra_runtime_grammar as grammar_check

MODERN_ONLY = "try:\n    pass\nexcept TypeError, ValueError:\n    pass\n"
UNIVERSAL = "try:\n    pass\nexcept (TypeError, ValueError):\n    pass\n"


class RuntimeGrammarCheckTests(SimpleTestCase):
    """The check must fail closed on grammar/runtime mismatches."""

    def _run_against(self, source: str, target: tuple[int, int]) -> int:
        with tempfile.TemporaryDirectory() as tmp:
            component = Path(tmp) / "component"
            component.mkdir()
            (component / "main.py").write_text(source, encoding="utf-8")
            with (
                mock.patch.object(grammar_check, "ROOT", Path(tmp)),
                mock.patch.object(grammar_check, "RUNTIME_TARGETS", {"component": target}),
            ):
                return grammar_check.main()

    def test_universal_syntax_passes_older_target(self) -> None:
        self.assertEqual(self._run_against(UNIVERSAL, (3, 11)), 0)

    def test_pep758_except_fails_python311_target(self) -> None:
        # The exact regression this check exists for: parenthesis-less multi-except
        # is 3.14 grammar and must never reach a python311 deployment artifact.
        self.assertEqual(self._run_against(MODERN_ONLY, (3, 11)), 1)

    def test_pep758_except_passes_python314_target(self) -> None:
        self.assertEqual(self._run_against(MODERN_ONLY, (3, 14)), 0)

    def test_missing_registered_directory_fails_closed(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(grammar_check, "ROOT", Path(tmp)),
            mock.patch.object(grammar_check, "RUNTIME_TARGETS", {"does-not-exist": (3, 11)}),
        ):
            self.assertEqual(grammar_check.main(), 1)

    def test_registered_targets_exist_in_repository(self) -> None:
        # Guard the registry itself: a renamed component must not silently
        # drop out of grammar enforcement via the missing-directory path.
        for rel_dir in grammar_check.RUNTIME_TARGETS:
            self.assertTrue((grammar_check.ROOT / rel_dir).is_dir(), rel_dir)

    def test_current_repository_components_pass(self) -> None:
        self.assertEqual(grammar_check.main(), 0)
