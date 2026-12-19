"""Scanner-semantics pins for verify_templates_and_assets.py.

The CSP inventory scanners are security gates whose failure modes are silent:
a missed inline script or style element passes review invisible until the
runtime CSP merely breaks rendering. These pins reproduce the adversarial
inputs each hardening round closed — quoted-attribute confusion (CodeRabbit
on #515), comment decoys, case folding, delimiter looseness — so future
scanner edits cannot silently re-open a confirmed-evasion class.
"""

from django.test import SimpleTestCase

from scripts.checks.verify_templates_and_assets import (
    iter_inline_script_blocks,
    iter_style_element_opens,
)


class ScriptScannerMatrixTests(SimpleTestCase):
    def assert_count(self, template: str, expected: int) -> None:
        found = len(list(iter_inline_script_blocks(template)))
        self.assertEqual(found, expected, f"{template[:60]!r}: found {found}, expected {expected}")

    def test_baseline_detection(self):
        self.assert_count("<script>x</script>", 1)
        self.assert_count("<SCRIPT>x</SCRIPT>", 1)
        self.assert_count("<script>a</script><script>b</script>", 2)

    def test_tagname_continuation_is_not_script(self):
        self.assert_count("<scriptx>x</scriptx>", 0)

    def test_external_src_is_not_inline(self):
        self.assert_count('<script src="x.js">x</script>', 0)
        self.assert_count('<script data-src="decoy">x</script>', 1)

    def test_comment_decoys(self):
        self.assert_count("<!-- <script src=x> --><script>run()</script>", 1)

    def test_src_token_inside_attribute_value(self):
        self.assert_count('<script data-note=" src=x">run()</script>', 1)

    def test_unterminated_block_fails_closed(self):
        self.assert_count("<script>never closed", 1)

    def test_quoted_comment_decoy_cannot_hide_script(self):
        # CodeRabbit on #515: '<!--' inside a quoted attribute is data, not a
        # comment opening — the naive substring walk skipped to EOF and missed
        # the real script (false-negative, the dangerous direction).
        self.assert_count('<div title="<!--"></div><script>alert(1)</script>', 1)

    def test_script_text_inside_attribute_is_not_an_element(self):
        # Inverse confusion: '<script' inside attribute values is data — the
        # walk must consume foreign tags quote-aware rather than reporting
        # phantoms (false-positive).
        self.assert_count('<div title="<script>">x</div>', 0)

    def test_foreign_tag_with_quoted_gt_does_not_end_early(self):
        self.assert_count('<input value="a>b"><script>y</script>', 1)

    def test_end_tag_attributes_cannot_hide_markup(self):
        self.assert_count('</div x="<!--"><script>y</script>', 1)

    def test_bare_angle_bracket_is_literal_text(self):
        self.assert_count("plain < text <script>y</script>", 1)


class StyleScannerMatrixTests(SimpleTestCase):
    def assert_count(self, template: str, expected: int) -> None:
        found = len(list(iter_style_element_opens(template)))
        self.assertEqual(found, expected, f"{template[:60]!r}: found {found}, expected {expected}")

    def test_baseline_detection(self):
        self.assert_count("<style>x</style>", 1)
        self.assert_count("<STYLE>x</STYLE>", 1)
        self.assert_count('<style media="print">x</style>', 1)

    def test_tagname_continuation_is_not_style(self):
        self.assert_count("<stylex>x</stylex>", 0)
        self.assert_count("<styles>x</styles>", 0)

    def test_comment_decoys(self):
        self.assert_count("<!-- <style>decoy</style> -->", 0)
        self.assert_count("<!-- <style> --><style>real</style>", 1)

    def test_quoted_comment_decoy_cannot_hide_style(self):
        self.assert_count('<div title="<!--"></div><style>body{color:red}</style>', 1)

    def test_style_text_inside_attribute_is_not_an_element(self):
        self.assert_count('<div title="<style>">x</div>', 0)
