"""Direct tests for extractor.tasks.tasks_parsing pure helpers."""

from decimal import Decimal
from unittest.mock import patch

from django.test import SimpleTestCase

import extractor.tasks.tasks_parsing as tp
from extractor.documents import file_markup as fm


class CleanValTests(SimpleTestCase):
    def test_none_and_sentinels(self):
        for v in (None, "", "unknown", "N/A", "none", "null", "undefined", "  "):
            self.assertIsNone(tp._clean_val(v), v)

    def test_real_value_stripped(self):
        self.assertEqual(tp._clean_val("  Hello  "), "Hello")

    def test_non_string_coerced(self):
        self.assertEqual(tp._clean_val(2020), "2020")


class FallbackDocTypeTests(SimpleTestCase):
    def test_pdf(self):
        self.assertEqual(tp.fallback_doc_type("report.pdf"), "PDF")

    def test_video_extensions(self):
        # VIDEO_FILE_EXTENSIONS = (.mp4, .mov, .m4v, .webm); .mkv is not supported.
        for name in ("clip.mp4", "movie.mov", "talk.m4v", "clip.webm"):
            self.assertEqual(tp.fallback_doc_type(name), "VIDEO", name)
        self.assertEqual(tp.fallback_doc_type("movie.mkv"), "IMAGE")

    def test_default_image(self):
        self.assertEqual(tp.fallback_doc_type("scan.png"), "IMAGE")
        self.assertEqual(tp.fallback_doc_type("notes.txt"), "IMAGE")


class OcrCacheKeyTests(SimpleTestCase):
    def test_owner_from_dict(self):
        self.assertEqual(tp.ocr_cache_key("h1", {"uploaded_by_id": 42}), "ocr:42:h1")

    def test_owner_from_object(self):
        class Doc:
            uploaded_by_id = "u-9"

        self.assertEqual(tp.ocr_cache_key("h1", Doc()), "ocr:u-9:h1")

    def test_public_doc_uses_shared_bucket(self):
        self.assertEqual(tp.ocr_cache_key("h1", {"is_public": True}), "ocr:public:h1")

    def test_unowned_private_doc_gets_isolated_bucket(self):
        self.assertEqual(tp.ocr_cache_key("h1", {}), "ocr:unowned:unknown:h1")
        self.assertEqual(tp.ocr_cache_key("h1", None), "ocr:unowned:unknown:h1")
        self.assertEqual(tp.ocr_cache_key("h1", {"id": "documents:9"}), "ocr:unowned:documents:9:h1")


class SanitizeYamlBlockTests(SimpleTestCase):
    def test_plain_scalar_gets_quoted(self):
        out = fm.sanitize_yaml_block("title: My Book")
        self.assertEqual(out, 'title: "My Book"')

    def test_double_quoted_value_untouched(self):
        out = fm.sanitize_yaml_block('title: "Already Quoted"')
        self.assertEqual(out, 'title: "Already Quoted"')

    def test_single_quoted_value_unwrapped_then_quoted(self):
        out = fm.sanitize_yaml_block("author: 'Ibn Baz'")
        self.assertEqual(out, 'author: "Ibn Baz"')

    def test_single_quoted_hash_preserved(self):
        # '#' inside single quotes is literal — must not be stripped.
        out = fm.sanitize_yaml_block("title: 'Book #1'")
        self.assertEqual(out, 'title: "Book #1"')

    def test_trailing_comment_stripped_from_plain_scalar(self):
        out = fm.sanitize_yaml_block("title: Real Title # a comment")
        self.assertEqual(out, 'title: "Real Title"')

    def test_embedded_quotes_and_backslashes_escaped(self):
        out = fm.sanitize_yaml_block('title: Say "hi" \\ path')
        self.assertIn('\\"hi\\"', out)
        self.assertIn("\\\\", out)

    def test_non_scalar_lines_untouched(self):
        raw = "- list item\n  nested: value\n# comment"
        out = fm.sanitize_yaml_block(raw)
        self.assertIn("- list item", out)
        self.assertIn("# comment", out)

    def test_multiline_block(self):
        raw = "title: T\nauthor: A\nlanguage: en"
        lines = fm.sanitize_yaml_block(raw).splitlines()
        self.assertEqual(len(lines), 3)
        self.assertTrue(all('"' in line for line in lines))


class ParseYamlMetadataTests(SimpleTestCase):
    def _defaults(self):
        return {
            "default_title": "DefTitle",
            "default_author": "DefAuthor",
            "default_lang": "en",
            "default_doc_type": "PDF",
        }

    def test_empty_block_returns_defaults(self):
        parsed = tp.parse_yaml_metadata("", **self._defaults())
        self.assertEqual(parsed["title"], "DefTitle")
        self.assertIsNone(parsed["isbn"])

    def test_valid_yaml_parsed(self):
        parsed = tp.parse_yaml_metadata("title: Real Title\nauthor: Someone\n", **self._defaults())
        self.assertEqual(parsed["title"], "Real Title")
        self.assertEqual(parsed["author"], "Someone")

    def test_keys_normalized_lowercase(self):
        parsed = tp.parse_yaml_metadata("TITLE: Upper Key\n", **self._defaults())
        self.assertEqual(parsed["title"], "Upper Key")

    def test_sentinel_values_fall_back_to_defaults(self):
        parsed = tp.parse_yaml_metadata("title: unknown\nauthor: N/A\n", **self._defaults())
        self.assertEqual(parsed["title"], "DefTitle")
        self.assertEqual(parsed["author"], "DefAuthor")

    def test_non_dict_yaml_falls_back(self):
        parsed = tp.parse_yaml_metadata("- just\n- a\n- list\n", **self._defaults())
        self.assertEqual(parsed["title"], "DefTitle")

    def test_unparseable_yaml_falls_back_after_sanitize(self):
        # Tab-indented block scalar is a YAML scanner error that the
        # sanitizer cannot repair, so both attempts fail -> defaults.
        parsed = tp.parse_yaml_metadata("title: ok\n\t- bad indent\n", **self._defaults())
        self.assertEqual(parsed["title"], "DefTitle")

    def test_optional_fields_extracted(self):
        raw = "isbn: 978-3-16\nlicense_type: CC-BY\ndoi: 10.1/x\n"
        parsed = tp.parse_yaml_metadata(raw, **self._defaults())
        self.assertEqual(parsed["isbn"], "978-3-16")
        self.assertEqual(parsed["license_type"], "CC-BY")
        self.assertEqual(parsed["doi"], "10.1/x")


class ChunkSizeForLanguageTests(SimpleTestCase):
    def test_arabic_variants_get_small_chunks(self):
        for lang in ("ar", "ar-EG", "ARA", "arabic", "arb"):
            self.assertEqual(tp.chunk_size_for_language(lang), 500, lang)

    def test_marathi_not_misclassified_as_arabic(self):
        # Regression: bare "ar" substring check used to hit Marathi etc.
        for lang in ("mr", "hu", "ro"):
            self.assertEqual(tp.chunk_size_for_language(lang), 1200, lang)

    def test_default_and_empty(self):
        self.assertEqual(tp.chunk_size_for_language("en"), 1200)
        self.assertEqual(tp.chunk_size_for_language(""), 1200)
        self.assertEqual(tp.chunk_size_for_language(None), 1200)


class SplitMarkdownIntoChunksTests(SimpleTestCase):
    def test_short_text_single_chunk(self):
        self.assertEqual(tp.split_markdown_into_chunks("short"), ["short"])

    def test_empty_text(self):
        self.assertEqual(tp.split_markdown_into_chunks(""), [""])

    def test_splits_on_heading_boundary(self):
        # Build text with a heading near the 80% mark of a small window.
        chunk = 200
        filler = "x" * 150
        text = filler + "\n## Section Two\n" + "y" * 100
        chunks = tp.split_markdown_into_chunks(text, max_chars=chunk)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(any("## Section Two" in c for c in chunks))

    def test_no_boundary_falls_back_to_hard_split(self):
        text = "a" * 500  # no newlines at all
        chunks = tp.split_markdown_into_chunks(text, max_chars=200)
        self.assertEqual(len(chunks), 3)
        self.assertTrue(all(len(c) <= 200 for c in chunks))

    def test_respects_max_chars(self):
        text = ("word " * 100) + "\n\n" + ("more " * 100)
        chunks = tp.split_markdown_into_chunks(text, max_chars=300)
        for c in chunks:
            self.assertLessEqual(len(c), 300)


class ExtractCountFromPagesNodeTests(SimpleTestCase):
    def _content(self, inner: bytes) -> bytes:
        return b"prefix /Type/Pages " + inner + b" suffix"

    def test_extracts_count(self):
        content = self._content(b"/Count 42")
        idx = content.find(b"/Type")
        self.assertEqual(tp._extract_count_from_pages_node(content, idx), 42)

    def test_whitespace_variants(self):
        content = self._content(b"/Type /Pages\n/Count\t17")
        idx = content.find(b"/Type")
        self.assertEqual(tp._extract_count_from_pages_node(content, idx), 17)

    def test_not_pages_node_returns_none(self):
        content = b"/Type/Page /Count 5"
        idx = content.find(b"/Type")
        self.assertIsNone(tp._extract_count_from_pages_node(content, idx))

    def test_count_too_far_returns_none(self):
        content = self._content(b"/" + b"x" * 250 + b"/Count 9")
        idx = content.find(b"/Type")
        self.assertIsNone(tp._extract_count_from_pages_node(content, idx))

    def test_no_digits_returns_none(self):
        content = self._content(b"/Count abc")
        idx = content.find(b"/Type")
        self.assertIsNone(tp._extract_count_from_pages_node(content, idx))


class DetermineActualPageCountTests(SimpleTestCase):
    def test_video_returns_zero(self):
        self.assertEqual(tp.determine_actual_page_count("/tmp/x.mp4", "VIDEO"), 0)

    def test_non_pdf_returns_one(self):
        self.assertEqual(tp.determine_actual_page_count("/tmp/x.png", "IMAGE"), 1)

    def test_dummy_pdf_header_short_circuits(self):
        import tempfile

        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as f:
            f.write(b"%PDF-1.4 Dummy PDF Content rest")
            path = f.name
        try:
            self.assertEqual(tp.determine_actual_page_count(path, "PDF"), 1)
        finally:
            import os

            os.unlink(path)

    def test_counts_page_tokens(self):
        import tempfile

        body = b"".join(b"/Type /Page\n" for _ in range(5))
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as f:
            f.write(b"%PDF-1.4\n" + body)
            path = f.name
        try:
            self.assertEqual(tp.determine_actual_page_count(path, "PDF"), 5)
        finally:
            import os

            os.unlink(path)


class ExtractCachedOcrTests(SimpleTestCase):
    @patch("extractor.surreal_db.kv_cache_get")
    def test_none_doc_returns_none(self, mock_get):
        self.assertIsNone(tp.extract_cached_ocr("h", "/tmp/x", "x.pdf", doc=None))
        mock_get.assert_not_called()

    @patch("extractor.surreal_db.kv_cache_get", return_value=None)
    def test_cache_miss_returns_none(self, _mock_get):
        self.assertIsNone(tp.extract_cached_ocr("h", "/tmp/x", "x.pdf", doc={"uploaded_by_id": 1}))

    @patch("extractor.surreal_db.kv_cache_get")
    def test_cache_hit_returns_tuple(self, mock_get):
        mock_get.return_value = {
            "raw_markdown": "# cached",
            "document_type": "PDF",
            "page_count": 3,
        }
        result = tp.extract_cached_ocr("h", "/tmp/x", "x.pdf", doc={"uploaded_by_id": 1})
        self.assertIsNotNone(result)
        text, doc_type, page_cnt, cost, _it, _ot = result
        self.assertEqual(text, "# cached")
        self.assertEqual(doc_type, "PDF")
        self.assertEqual(page_cnt, 3)
        self.assertEqual(cost, Decimal("0.0"))

    @patch("extractor.surreal_db.kv_cache_get")
    def test_cache_hit_falls_back_doc_type_and_page_count(self, mock_get):
        mock_get.return_value = {"raw_markdown": "md"}
        with patch.object(tp, "determine_actual_page_count", return_value=9) as mock_pages:
            result = tp.extract_cached_ocr("h", "/tmp/x.pdf", "x.pdf", doc={"uploaded_by_id": 1})
        self.assertEqual(result[1], "PDF")  # fallback_doc_type from .pdf
        self.assertEqual(result[2], 9)
        mock_pages.assert_called_once()


class OcrCacheCostReattachmentTests(SimpleTestCase):
    """Round-9 R9-1 / lens B1: cache hits must re-attach the producing
    execution's spend — a hit is only reachable when that spend never
    committed anywhere durable, and zero-cost hits were budget evasion."""

    @patch("extractor.surreal_db.kv_cache_get")
    def test_hit_reattaches_cached_cost_and_tokens(self, mock_get):
        mock_get.return_value = {
            "raw_markdown": "# cached",
            "document_type": "PDF",
            "page_count": 3,
            "cost_usd": "0.025",
            "input_tokens": 100,
            "output_tokens": 50,
        }
        result = tp.extract_cached_ocr("h", "/tmp/x", "x.pdf", doc={"uploaded_by_id": 1})
        self.assertIsNotNone(result)
        self.assertEqual(result.cost_usd, Decimal("0.025"))
        self.assertEqual(result.input_tokens, 100)
        self.assertEqual(result.output_tokens, 50)

    @patch("extractor.surreal_db.kv_cache_get")
    def test_legacy_entry_without_cost_reads_zero_not_error(self, mock_get):
        mock_get.return_value = {"raw_markdown": "# legacy", "document_type": "PDF", "page_count": 1}
        result = tp.extract_cached_ocr("h", "/tmp/x", "x.pdf", doc={"uploaded_by_id": 1})
        self.assertIsNotNone(result)
        self.assertEqual(result.cost_usd, Decimal("0.0"))
        self.assertEqual(result.input_tokens, 0)

    @patch("extractor.surreal_db.kv_cache_get")
    def test_malformed_cost_reads_zero_not_crash(self, mock_get):
        mock_get.return_value = {"raw_markdown": "# weird", "cost_usd": "not-a-number"}
        result = tp.extract_cached_ocr("h", "/tmp/x.pdf", "x.pdf", doc={"uploaded_by_id": 1})
        self.assertIsNotNone(result)
        self.assertEqual(result.cost_usd, Decimal("0.0"))
