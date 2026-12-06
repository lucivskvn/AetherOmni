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
