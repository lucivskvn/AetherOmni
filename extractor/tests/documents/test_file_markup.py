from django.test import TestCase

from extractor.documents import file_markup


class FileMarkupTestCase(TestCase):
    """Direct unit tests for file_markup.py functions."""

    def test_clean_html_content(self):
        dirty_html = "<script>alert('unsafe');</script><p>Safe content</p> <a href='javascript:void(0)'>Link</a>"
        clean = file_markup.clean_html_content(dirty_html)
        self.assertNotIn("script", clean)
        self.assertIn("Safe content", clean)
        self.assertNotIn("javascript", clean)

    def test_render_markdown_to_html(self):
        markdown_text = "# Header\nSome **bold** text."
        html = file_markup.render_markdown_to_html(markdown_text)
        self.assertIn("<h1>Header</h1>", html)
        self.assertIn("<strong>bold</strong>", html)

    def test_yaml_frontmatter_escapes_line_breaks(self):
        self.assertEqual(file_markup._escape_yaml_val("A\r\nB"), r"A\r\nB")

    def test_render_markdown_safe_footnote_rendering(self):
        md_text = "Here is a statement with a footnote reference[^1].\n\n[^1]: Note description text."
        html = file_markup.render_markdown_to_html(md_text)
        self.assertIn("footnote", html)
        self.assertIn("Note description text", html)

    def test_sanitize_yaml_block_escapes_backslashes(self):
        import yaml

        raw_yaml = "title: Introduction to \\theta calculus\nauthor: Dr. O'Connor\npath: C:\\data\\documents\n"
        sanitized = file_markup.sanitize_yaml_block(raw_yaml)
        parsed = yaml.safe_load(sanitized)
        self.assertIsInstance(parsed, dict)
        self.assertEqual(parsed.get("title"), "Introduction to \\theta calculus")
        self.assertEqual(parsed.get("author"), "Dr. O'Connor")
        self.assertEqual(parsed.get("path"), "C:\\data\\documents")


class ArabicLayoutTestCase(TestCase):
    """Tests the Arabic and RTL typography layout parser."""

    def test_apply_arabic_layout_detection(self):
        from extractor.documents.file_markup import apply_arabic_layout

        arabic_html = "<p>مرحبا بكم في منصة إيثير أومني</p>"
        result = apply_arabic_layout(arabic_html)
        self.assertIn('dir="rtl"', result)
        self.assertIn('class="arabic-text"', result)

    def test_apply_arabic_layout_latin_passthrough(self):
        from extractor.documents.file_markup import apply_arabic_layout

        english_html = "<p>Welcome to KORDA</p>"
        result = apply_arabic_layout(english_html)
        self.assertNotIn('dir="rtl"', result)
        self.assertNotIn('class="arabic-text"', result)
