"""Tests for scripts/checks/check_security_boundaries.py and scripts/checks/check_code_quality.py.

Both are fail-closed CI gates; these tests verify they pass on the real tree,
report violations, and that the underlying check helpers behave correctly.
"""

import contextlib
import io
from pathlib import Path
from unittest.mock import patch

import yaml
from django.test import SimpleTestCase

from scripts.checks import check_code_quality, check_security_boundaries


class SecurityBoundariesTestCase(SimpleTestCase):
    def setUp(self):
        check_security_boundaries.FAILURES.clear()

    def tearDown(self):
        check_security_boundaries.FAILURES.clear()

    def _run_main(self):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            rc = check_security_boundaries.main()
        return rc, stdout.getvalue()

    def test_main_passes_on_real_repository(self):
        rc, out = self._run_main()
        self.assertEqual(rc, 0, out)
        self.assertIn("All Phase-0 security boundary checks passed", out)

    def test_check_helper_records_failure(self):
        check_security_boundaries.check(True, "ok thing")
        check_security_boundaries.check(False, "bad thing")
        self.assertEqual(check_security_boundaries.FAILURES, ["bad thing"])

    def test_missing_file_fails_closed(self):
        real_read = check_security_boundaries.read

        def doctored_read(rel):
            if rel == "infra/pulumi/components.py":
                return ""
            return real_read(rel)

        # read() itself appends 'missing file' only for absent paths; an empty
        # string still fails every components assertion, proving fail-closed.
        with patch.object(check_security_boundaries, "read", side_effect=doctored_read):
            rc, _ = self._run_main()
        self.assertEqual(rc, 1)


class CodeQualityGateTestCase(SimpleTestCase):
    def _audit(self, source: str):
        # audit_file resolves paths relative to repo ROOT, so fixtures must
        # live inside the tree (extractor/ is scanned; tests/ fixtures are fine
        # here because audit_file does not apply the EXCLUDE_DIRS filter).
        fixture = Path(check_code_quality.ROOT) / "extractor" / "_gate_fixture_tmp.py"
        fixture.write_text(source, encoding="utf-8")
        try:
            return check_code_quality.audit_file(fixture)
        finally:
            fixture.unlink(missing_ok=True)

    def test_clean_function_passes(self):
        errors, _literals = self._audit("def f(x):\n    return x + 1\n")
        self.assertEqual(errors, [])

    def test_deep_nesting_flagged(self):
        source = "def f(x):\n"
        for i in range(18):
            source += "    " * (i + 1) + f"if x > {i}:\n"
        source += "    " * 19 + "return x\n"
        errors, _ = self._audit(source)
        self.assertTrue(any("omplexity" in e or "Cognitive" in e for e in errors), errors)

    def test_duplicate_literals_aggregated(self):
        dup_errors = check_code_quality._aggregate_duplicate_literals(
            {"a-very-long-literal-value": ["f1:1", "f2:2", "f3:3", "f4:4"]}
        )
        self.assertEqual(len(dup_errors), 1)
        self.assertIn("repeated 4 times", dup_errors[0])

        self.assertEqual(
            check_code_quality._aggregate_duplicate_literals({"a-very-long-literal-value": ["f1:1", "f2:2"]}),
            [],
        )

    def test_main_passes_on_real_repository(self):
        stderr = io.StringIO()
        stdout = io.StringIO()
        with contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(stdout):
            rc = check_code_quality.main()
        self.assertEqual(rc, 0, stderr.getvalue())


class AstGrepRuleContractTestCase(SimpleTestCase):
    def _load_rule(self, name: str) -> dict:
        path = Path(check_code_quality.ROOT) / ".agents" / "rules" / name
        data: dict = yaml.safe_load(path.read_text(encoding="utf-8"))
        return data

    def test_replaceall_fix_preserves_regex_semantics(self):
        rule = self._load_rule("js-prefer-replaceall.yml")
        self.assertEqual(rule["fix"], "$STR.replaceAll(/$PAT/g, $REPL)")
        self.assertNotIn("'$PAT'", rule["fix"])
        replacement_constraint = rule["constraints"]["REPL"]["not"]["regex"]
        self.assertIn("&", replacement_constraint)

    def test_duplicate_character_class_rule_is_disabled_as_unimplementable(self):
        rule = self._load_rule("js-no-duplicate-char-class.yml")
        self.assertEqual(rule["severity"], "off")
