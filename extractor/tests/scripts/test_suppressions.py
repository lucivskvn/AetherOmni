from unittest.mock import patch

from django.test import TestCase

from scripts.checks import check_suppressions


class CheckSuppressionsTestCase(TestCase):
    """Tests for scripts/checks/check_suppressions.py static analysis suppression validator."""

    @patch("scripts.checks.check_suppressions.changed_lines")
    def test_valid_suppressions_pass(self, mock_changed):
        mock_changed.return_value = [
            ("file.py", 10, f"url = 'http://test'  #{'nosec'} B310"),
            (
                "file.py",
                11,
                f"res = requests.get(url)  #{'nosemgrep'}: python.lang.security.audit.req -- trusted internal endpoint",
            ),
            ("file.py", 12, f"val = eval(expr)  #{'NOSONAR'} python:S1523 -- sandboxed execution"),
        ]

        result = check_suppressions.main()
        self.assertEqual(result, 0)

    @patch("scripts.checks.check_suppressions.changed_lines")
    def test_invalid_suppressions_fail(self, mock_changed):
        mock_changed.return_value = [
            ("file.py", 10, f"url = 'http://test'  #{'nosec'}"),
            (
                "file.py",
                11,
                f"res = requests.get(url)  #{'nosemgrep'}",
            ),
            ("file.py", 12, f"val = eval(expr)  #{'NOSONAR'}"),
        ]

        result = check_suppressions.main()
        self.assertEqual(result, 1)

    @patch("scripts.checks.check_suppressions.changed_lines")
    def test_round14_dialects_bare_forms_fail(self, mock_changed):
        """GATE-F4: bare noqa/type-ignore/pragma/eslint-disable suppress whole
        linter classes with no audit trail — they must be violations."""
        mock_changed.return_value = [
            ("file.py", 10, "x = eval(expr)  #" + "noqa"),
            ("file.py", 11, "x = eval(expr)  #" + "noqa:  "),
            ("file.py", 12, "y = obj.attr  # type: " + "ignore"),
            ("file.py", 13, "def f(): pass  # pragma: no " + "cover"),
            ("file.js", 14, "x();  // eslint-disable-next" + "-line"),
        ]

        result = check_suppressions.main()
        self.assertEqual(result, 1)

    @patch("scripts.checks.check_suppressions.changed_lines")
    def test_round14_dialects_identified_forms_pass(self, mock_changed):
        mock_changed.return_value = [
            ("file.py", 10, "x = eval(expr)  #" + "noqa: S307"),
            ("file.py", 12, "y = obj.attr  # type: " + "ignore[attr-defined]"),
            ("file.py", 13, "def f(): pass  # pragma: no " + "cover -- unreachable except in production"),
            ("file.js", 14, "x();  // eslint-disable-next" + "-line no-eval"),
        ]

        result = check_suppressions.main()
        self.assertEqual(result, 0)

    @patch("scripts.checks.check_suppressions.changed_lines")
    def test_round14_dialects_scoped_out_of_prose(self, mock_changed):
        """Documentation prose may discuss these tokens: suppression syntax only
        exists in its own language, so non-code files are out of scope."""
        mock_changed.return_value = [
            ("docs/guide.md", 10, "Use #" + "noqa sparingly, never bare."),
            ("docs/guide.md", 11, "The eslint-disable" + "-next-line form requires a rule."),
            ("README.md", 12, "pragma: no " + "cover shrinks the denominator."),
        ]

        result = check_suppressions.main()
        self.assertEqual(result, 0)

    def test_parse_diff_added_lines(self):
        sample_diff = (
            "diff --git a/test.py b/test.py\n"
            "--- a/test.py\n"
            "+++ b/test.py\n"
            "@@ -5,3 +5,4 @@\n"
            " unchanged line\n"
            "+added line 1\n"
            "+added line 2\n"
            "-removed line\n"
        )
        lines = check_suppressions._parse_diff_added_lines(sample_diff)
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0], ("test.py", 6, "added line 1"))
        self.assertEqual(lines[1], ("test.py", 7, "added line 2"))

    @patch("scripts.checks.check_suppressions.subprocess.run")
    def test_read_untracked_files(self, mock_subproc):
        from unittest.mock import MagicMock

        mock_subproc.return_value = MagicMock(stdout="README.md\n")
        lines = check_suppressions._read_untracked_files()
        self.assertIsInstance(lines, list)

    @patch("scripts.checks.check_suppressions.GIT", None)
    def test_changed_lines_requires_git(self):
        with self.assertRaises(RuntimeError):
            check_suppressions.changed_lines()


class MergeBaseValidationTestCase(TestCase):
    """GATE-F1 hardening pins: the CI base ref is the one non-constant input
    to the scanner's git invocation — it must be shape-validated and resolved
    to a literal sha before use."""

    def test_flag_shaped_base_rejected(self):
        from scripts.checks.check_suppressions import changed_lines

        with self.assertRaises(RuntimeError):
            changed_lines("--output=/tmp/pwned")

    def test_metachar_base_rejected(self):
        from scripts.checks.check_suppressions import changed_lines

        with self.assertRaises(RuntimeError):
            changed_lines("main;rm -rf /")

    def test_dotdot_base_rejected(self):
        # ``..`` inside a ref is range syntax — validating it away keeps the
        # diff anchored to exactly one revision expression.
        from scripts.checks.check_suppressions import changed_lines

        with self.assertRaises(RuntimeError):
            changed_lines("main..HEAD")

    def test_valid_base_resolves(self):
        from scripts.checks.check_suppressions import changed_lines

        # HEAD is always a valid base in a committed worktree; the scan of
        # HEAD...HEAD is trivially empty but proves the resolution path.
        rows = changed_lines("HEAD")
        self.assertIsInstance(rows, list)
