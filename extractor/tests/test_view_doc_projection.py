"""Direct tests for extractor.views.view_doc_projection facade."""

from django.test import SimpleTestCase

from extractor.views import view_doc_projection as vdp


class ReExportTests(SimpleTestCase):
    """The facade must keep historical import paths resolving to the leaf."""

    def test_projection_helpers_reexported(self):
        from extractor import document_projection as leaf

        for name in (
            "build_synthetic_surreal_doc",
            "build_users_map",
            "doc_owner_id",
            "extract_clean_doc_uuid",
            "get_offline_surreal_doc",
            "parse_user_query_ids",
            "wrap_surreal_doc",
        ):
            self.assertIs(getattr(vdp, name), getattr(leaf, name), name)


class RenderSanitizedMarkdownTests(SimpleTestCase):
    def test_returns_safe_string(self):
        from django.utils.safestring import SafeString

        result = vdp._render_sanitized_markdown("**bold** text")
        self.assertIsInstance(result, SafeString)
        self.assertIn("bold", result)

    def test_script_tags_sanitized(self):
        result = vdp._render_sanitized_markdown("<script>alert(1)</script>hello")
        # The element is stripped; its text may remain as inert text.
        self.assertNotIn("<script", str(result))
        self.assertIn("<p>hello</p>", str(result))

    def test_empty_input(self):
        result = vdp._render_sanitized_markdown("")
        self.assertEqual(str(result).strip(), "")
