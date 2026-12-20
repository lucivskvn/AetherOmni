"""Unit pins for the CWE-117 log-injection hardening helper."""

import unittest

from extractor.log_security import logsafe

BACKSLASH = chr(92)


class LogsafeTests(unittest.TestCase):
    def test_newline_escaped_to_visible_two_character_sequence(self):
        result = logsafe("safe\n[ERROR] forged")
        self.assertNotIn("\n", result)
        self.assertIn("safe" + BACKSLASH + "n[ERROR] forged", result)

    def test_carriage_return_and_tab_escaped(self):
        result = logsafe("a\rb\tc")
        self.assertNotIn("\r", result)
        self.assertNotIn("\t", result)
        self.assertEqual(result, "a" + BACKSLASH + "rb" + BACKSLASH + "tc")

    def test_other_control_characters_dropped(self):
        # NUL, BEL, ESC, DEL and C1 range carry no forensic value in single-line
        # telemetry and are removed outright.
        result = logsafe("x\x00y\x07z\x1bw\x7fv\x85u")
        self.assertEqual(result, "xyzwvu")

    def test_printable_content_never_altered(self):
        specimen = "report final (v2) — déjà vu: 100% [style-src-attr] https://x.example/a?b=c#d"
        self.assertEqual(logsafe(specimen), specimen)

    def test_non_string_input_coerced(self):
        self.assertEqual(logsafe(None), "None")
        self.assertEqual(logsafe(42), "42")

    def test_multiline_payload_collapses_to_single_line(self):
        forged = "real\n[WARNING] fake event user=admin\nmore"
        result = logsafe(forged)
        self.assertEqual(len(result.splitlines()), 1)


if __name__ == "__main__":
    unittest.main()
