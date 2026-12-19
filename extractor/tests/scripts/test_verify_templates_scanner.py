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


class StyleAttributeScannerTests(SimpleTestCase):
    """Mutation pins for the inline style attribute gate.

    The gate scans quote-blanked tag text: attribute *values* are spaces, so
    only genuine attribute-name positions can convict. Both directions are
    pinned because the failure modes differ in kind — a false negative lets
    the strict directive silently break rendering, while a false positive
    blocks legitimate templates at check time.
    """

    def convicts(self, template):
        from scripts.checks.verify_templates_and_assets import _STYLE_ATTR_RE, iter_all_tag_spans

        return any(_STYLE_ATTR_RE.search(blanked) for _start, _end, blanked in iter_all_tag_spans(template))

    def test_real_attributes_convict(self):
        self.assertTrue(self.convicts('<div style="display: none;">x</div>'))
        self.assertTrue(self.convicts('<div class="a" style="color: red">x</div>'))
        self.assertTrue(self.convicts('<div STYLE="color:red">x</div>'))
        self.assertTrue(self.convicts("<div style = 'color:red'>x</div>"))

    def test_conditional_template_attributes_convict(self):
        # The migration's own exam-timer pattern: the attribute name sits
        # outside quotes even when the whole attribute is conditional.
        self.assertTrue(self.convicts('<span {% if x %}style="display:none"{% endif %}>x</span>'))
        self.assertTrue(self.convicts('<span class="a" {% if x %} style="display:none" {% endif %}>x</span>'))

    def test_attribute_values_do_not_convict(self):
        self.assertFalse(self.convicts('<div title="use style=x here">x</div>'))
        self.assertFalse(self.convicts('<div title="style">x</div>'))
        self.assertFalse(self.convicts("<div data-tip='style=inline'>x</div>"))

    def test_similar_attribute_names_do_not_convict(self):
        self.assertFalse(self.convicts('<div data-style="component">x</div>'))
        self.assertFalse(self.convicts('<div xstyle="component">x</div>'))
        self.assertFalse(self.convicts('<div data-stylesheet="x">x</div>'))

    def test_comments_and_text_do_not_convict(self):
        self.assertFalse(self.convicts('<!-- <div style="x"> --><p>ok</p>'))
        self.assertFalse(self.convicts("<p>use style=x inline</p>"))

    def test_js_style_write_detection(self):
        from scripts.checks.verify_templates_and_assets import _JS_CSS_TEXT_RE, _JS_SET_ATTRIBUTE_STYLE_RE

        self.assertTrue(_JS_CSS_TEXT_RE.search("el.style.cssText = 'x';"))
        self.assertTrue(_JS_CSS_TEXT_RE.search("card.style.cssText ='x'"))
        self.assertTrue(_JS_SET_ATTRIBUTE_STYLE_RE.search("el.setAttribute('style', 'x')"))
        self.assertTrue(_JS_SET_ATTRIBUTE_STYLE_RE.search('el.setAttribute("style", x)'))
        # property-level CSSOM is the spec-exempt channel and must stay free
        self.assertFalse(_JS_CSS_TEXT_RE.search("el.style.display = 'none';"))
        self.assertFalse(_JS_SET_ATTRIBUTE_STYLE_RE.search("el.style.display = 'none';"))

    def test_django_comparison_operators_do_not_truncate_tag_scan(self):
        # Regression: {% if count > 0 %} inside a tag carries a bare '>' that
        # must not end the open-tag walk — a style attribute hidden behind the
        # comparison would otherwise evade the gate.
        self.assertTrue(self.convicts('<div {% if count > 0 %}style="display:none"{% endif %}>x</div>'))
        self.assertTrue(self.convicts('<div {% if a >= b %}class="c"{% endif %} style="x: y">z</div>'))
        # and the same constructs without a style attribute must scan clean
        self.assertFalse(self.convicts('<div {% if count > 0 %}class="a"{% endif %}>x</div>'))
        self.assertFalse(self.convicts('<div {{ widget_style }}class="a">x</div>'))

    def test_js_markup_string_attributes_convict(self):
        from scripts.checks.verify_templates_and_assets import _JS_MARKUP_STYLE_ATTR_RE

        # innerHTML-injected inline styles are refused at runtime under the
        # strict directive — the gate convicts them in generated markup.
        self.assertTrue(_JS_MARKUP_STYLE_ATTR_RE.search("el.innerHTML = '<div style=\"display:none\">'"))
        self.assertTrue(_JS_MARKUP_STYLE_ATTR_RE.search('const s = `<svg style="width:12px">`;'))
        self.assertTrue(_JS_MARKUP_STYLE_ATTR_RE.search("const s = `<x style='y'`"))
        # lookalikes must not convict: data-prefixed, suffixed, or spaced
        self.assertFalse(_JS_MARKUP_STYLE_ATTR_RE.search('const s = "data-style="x"";'))
        self.assertFalse(_JS_MARKUP_STYLE_ATTR_RE.search('const s = "xstyle="x"";'))
        # property-level writes never carry the attribute shape
        self.assertFalse(_JS_MARKUP_STYLE_ATTR_RE.search("el.style.display = 'none';"))


class ScanByteExactnessTests(SimpleTestCase):
    """Golden-output pins for the open-tag scan text itself.

    Conviction-only tests are blind to scan-text corruption: a scanner that
    mis-consumes Django construct terminators can emit phantom characters or
    drop real ones while the verdicts stay accidentally correct. These pins
    assert the exact blanked text so any structural drift convicts loudly.
    """

    def scan(self, content: str):
        from scripts.checks.verify_templates_and_assets import _scan_open_tag

        return _scan_open_tag(content, 1)

    def test_construct_terminator_consumed_exactly(self):
        end, text = self.scan('<div {% if x %}aria-current="step"{% endif %}>tail')
        # construct open/close delimiters copy verbatim; quoted content blanks
        self.assertEqual(text, "div {% if x %}aria-current=      {% endif %}")
        self.assertEqual(end, len('<div {% if x %}aria-current="step"{% endif %}'))

    def test_quoted_content_blanks_but_construct_text_visible(self):
        _end, text = self.scan('<a href="/x" {% if c %}style="display:none"{% endif %} class="y">')
        self.assertIn("style=", text)
        self.assertNotIn("display:none", text)  # declaration itself is quoted content — blanked
        self.assertEqual(text.count("{%"), 2)
        self.assertEqual(text.count("%}"), 2)

    def test_construct_inside_quotes_stays_quoted(self):
        # A {% inside a quoted attribute value is data, not a construct — the
        # scanner must not switch state mid-quote or the tag boundary corrupts.
        _end, text = self.scan('<div title="{% raw %}" class="x">tail')
        self.assertEqual(text, "div title=            class=   ")

    def test_unterminated_tag_consumes_remainder(self):
        end, text = self.scan('<div class="unclosed')
        self.assertIsNone(end)
        self.assertEqual(text, "div class=         ")

    def test_comparison_operators_copy_verbatim(self):
        _end, text = self.scan("<div {% if count > 0 %}x{% endif %}>")
        self.assertIn("count > 0", text)
