"""Direct tests for extractor.tasks.tasks_pipeline pure helpers."""

from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase

from extractor.tasks import tasks_pipeline as tp


class TruncateTests(SimpleTestCase):
    def test_none_and_empty(self):
        self.assertEqual(tp._truncate(None, 10), "")
        self.assertEqual(tp._truncate("", 10), "")

    def test_under_limit_unchanged(self):
        self.assertEqual(tp._truncate("abc", 10), "abc")

    def test_over_limit_truncated(self):
        self.assertEqual(tp._truncate("abcdefghij", 5), "abcde")


class IsUnknownValueTests(SimpleTestCase):
    def test_blank_and_placeholders(self):
        for v in (None, "", "  ", "unknown", "N/A", "None", "null", "undefined"):
            self.assertTrue(tp._is_unknown_value(v), v)

    def test_real_values(self):
        for v in ("Title", "0", "en"):
            self.assertFalse(tp._is_unknown_value(v), v)


class GetSetFieldValueTests(SimpleTestCase):
    def test_dict_roundtrip(self):
        d = {}
        tp._set_field_value(d, "k", "v")
        self.assertEqual(tp.get_field_value(d, "k"), "v")
        self.assertEqual(tp.get_field_value(d, "missing", "dflt"), "dflt")

    def test_object_roundtrip(self):
        obj = SimpleNamespace()
        tp._set_field_value(obj, "k", "v")
        self.assertEqual(tp.get_field_value(obj, "k"), "v")
        self.assertEqual(tp.get_field_value(obj, "missing", "dflt"), "dflt")


class ResolveDocTitleTests(SimpleTestCase):
    def test_real_title_kept(self):
        self.assertEqual(tp._resolve_doc_title("My Title", "file.pdf"), "My Title")

    def test_unknown_falls_back_to_filename(self):
        self.assertEqual(tp._resolve_doc_title("unknown", "my_doc-name.pdf"), "my doc name")

    def test_truncation_applied(self):
        self.assertEqual(len(tp._resolve_doc_title("x" * 300, "f.pdf")), tp._MAX_TITLE_LEN)

    def test_empty_filename_gives_untitled(self):
        self.assertEqual(tp._resolve_doc_title(None, ""), "Untitled")


class ResolveDocAuthorTests(SimpleTestCase):
    def test_real_author_kept(self):
        self.assertEqual(tp._resolve_doc_author("Jane Doe", "x.pdf"), "Jane Doe")

    def test_unknown_becomes_anonymous(self):
        self.assertEqual(tp._resolve_doc_author("n/a", "x.pdf"), "Anonymous")

    def test_sahih_filename_promotes_anonymous(self):
        self.assertEqual(tp._resolve_doc_author("Anonymous", "sahih-international.pdf"), "Sahih International")
        self.assertEqual(tp._resolve_doc_author("Divinely Guided", "Sahih_Bukhari.pdf"), "Sahih International")

    def test_named_author_on_sahih_file_unchanged(self):
        self.assertEqual(tp._resolve_doc_author("Real Author", "sahih.pdf"), "Real Author")


class UpdateDocMetadataTests(SimpleTestCase):
    def _meta(self, **kw):
        base = {"title": "T", "author": "A", "language": "en"}
        base.update(kw)
        return base

    def test_dict_target(self):
        doc = {"original_filename": "report.pdf"}
        tp._update_doc_metadata(doc, self._meta(title="Parsed Title"))
        self.assertEqual(doc["title"], "Parsed Title")
        self.assertEqual(doc["author"], "A")
        self.assertEqual(doc["language"], "en")

    def test_object_target(self):
        doc = SimpleNamespace(original_filename="report.pdf")
        tp._update_doc_metadata(doc, self._meta(author="Parsed Author"))
        self.assertEqual(doc.author, "Parsed Author")

    def test_unknown_language_defaults_english(self):
        doc = {"original_filename": "x.pdf"}
        tp._update_doc_metadata(doc, self._meta(language="unknown"))
        self.assertEqual(doc["language"], "English")

    def test_publication_year_extracts_four_digits(self):
        doc = {"original_filename": "x.pdf"}
        tp._update_doc_metadata(doc, self._meta(publication_year="published 1998 CE"))
        self.assertEqual(doc["publication_year"], "1998")

    def test_publication_year_no_digits_skipped(self):
        doc = {"original_filename": "x.pdf"}
        tp._update_doc_metadata(doc, self._meta(publication_year="undated"))
        self.assertNotIn("publication_year", doc)

    def test_doi_strips_url_scheme(self):
        doc = {"original_filename": "x.pdf"}
        tp._update_doc_metadata(doc, self._meta(doi="https://doi.org/10.1000/xyz"))
        self.assertEqual(doc["doi"], "10.1000/xyz")

    def test_optional_fields_only_set_when_present(self):
        doc = {"original_filename": "x.pdf"}
        tp._update_doc_metadata(doc, self._meta())
        self.assertNotIn("publisher", doc)
        self.assertNotIn("license_type", doc)
        self.assertNotIn("semantic_signature", doc)

    def test_unknown_optional_fields_skipped(self):
        doc = {"original_filename": "x.pdf"}
        tp._update_doc_metadata(doc, self._meta(publisher="unknown", license_type="n/a"))
        self.assertNotIn("publisher", doc)
        self.assertNotIn("license_type", doc)


class CheckPipelineActiveTests(SimpleTestCase):
    """Cancellation/failure fence consulted between pipeline stages."""

    def _doc(self, **kw):
        base = {"id": "documents:1", "status": "EXTRACTING"}
        base.update(kw)
        return base

    def _run(self, doc, expected_task=None):
        from extractor import surreal_db
        from extractor.task_state import CLOUD_TASK_NAME

        var = surreal_db.document_task_name
        token = var.set(expected_task or "")
        try:
            with patch.object(surreal_db, "get_document", return_value=doc):
                return tp.check_pipeline_active("doc-1"), CLOUD_TASK_NAME
        finally:
            var.reset(token)

    def test_missing_doc_aborts(self):
        result, _ = self._run(None)
        self.assertFalse(result)

    def test_failed_status_aborts(self):
        result, _ = self._run(self._doc(status="FAILED"))
        self.assertFalse(result)

    def test_cancel_requested_aborts(self):
        from extractor.task_state import CANCEL_REQUESTED

        result, _ = self._run(self._doc(**{CANCEL_REQUESTED: True}))
        self.assertFalse(result)

    def test_task_name_mismatch_aborts_when_expected_set(self):
        from extractor.task_state import CLOUD_TASK_NAME

        result, _ = self._run(self._doc(**{CLOUD_TASK_NAME: "other-task"}), expected_task="this-task")
        self.assertFalse(result)

    def test_task_name_match_continues(self):
        from extractor.task_state import CLOUD_TASK_NAME

        result, _ = self._run(self._doc(**{CLOUD_TASK_NAME: "this-task"}), expected_task="this-task")
        self.assertTrue(result)

    def test_no_expected_task_ignores_task_name(self):
        result, _ = self._run(self._doc(), expected_task=None)
        self.assertTrue(result)


class RefinementCacheKeyTests(SimpleTestCase):
    """The refine:{hash} KV cache must be tenant-scoped like the OCR cache."""

    def _run(self, doc):
        from extractor import surreal_db

        captured = {}

        def fake_kv_get(key):
            captured["key"] = key
            return None

        stage2_result = tp.Stage2Result("", "", [], 0.0, 0, 0)
        with (
            patch.object(surreal_db, "get_document", return_value=doc),
            patch.object(surreal_db, "get_system_settings", return_value={"selected_model": "auto"}),
            patch.object(surreal_db, "kv_cache_get", side_effect=fake_kv_get),
            patch.object(tp, "_execute_stage2_chunks_refinement", return_value=stage2_result) as mock_exec,
            patch.object(tp, "_persist_stage2_results", return_value=doc),
            patch.object(tp, "parse_yaml_metadata", return_value={}),
        ):
            tp.run_refinement_stage("# md", "doc-1")
        captured["exec_key"] = mock_exec.call_args.args[2] if mock_exec.call_args else None
        return captured

    def _doc(self, owner):
        return {
            "id": "documents:1",
            "status": "REFINING",
            "file_hash": "h1",
            "uploaded_by_id": owner,
            "refined_markdown": "",
            "yaml_metadata": "",
            "title": "t",
            "author": "a",
            "language": "en",
            "document_type": "PDF",
        }

    def test_cache_key_includes_owner(self):
        result = self._run(self._doc("owner-a"))
        self.assertEqual(result["key"], "refine:owner-a:h1")
        self.assertEqual(result["exec_key"], "refine:owner-a:h1")

    def test_different_owners_get_different_keys(self):
        self.assertNotEqual(self._run(self._doc("owner-a"))["key"], self._run(self._doc("owner-b"))["key"])

    def test_unowned_doc_uses_unowned_bucket(self):
        self.assertEqual(self._run(self._doc(None))["key"], "refine:unowned:h1")


class Stage2ChunksRefinementYamlTests(SimpleTestCase):
    """YAML metadata must come from the first SUCCESSFUL chunk, not strictly
    chunk index 1 — a failed first-chunk refinement must not discard metadata
    produced by later chunks."""

    def test_yaml_metadata_falls_back_to_later_chunk(self):
        def fake_refine(chunk, model_name=None):
            if "chunk1" in chunk:
                raise RuntimeError("chunk1 failed")
            return {
                "refined_markdown": "refined-2",
                "yaml_metadata": "title: From Chunk Two",
                "qa_dataset": [],
                "cost_usd": 0.01,
                "input_tokens": 1,
                "output_tokens": 1,
            }

        with (
            patch.object(tp, "split_markdown_into_chunks", return_value=["chunk1 text", "chunk2 text"]),
            patch.object(tp, "enforce_monthly_budget"),
            patch.object(tp, "run_stage2_editorial_refinement", side_effect=fake_refine),
        ):
            result = tp._execute_stage2_chunks_refinement("# md", "auto", "")

        self.assertEqual(result.yaml_metadata, "title: From Chunk Two")
        self.assertIn("chunk1 text", result.refined_markdown)
        self.assertIn("refined-2", result.refined_markdown)


class HeartbeatTests(SimpleTestCase):
    def test_beats_until_stop_event(self):
        import time

        from extractor import surreal_db

        var = surreal_db.document_task_name
        token = var.set("task-1")
        try:
            with (
                patch.object(tp, "_HEARTBEAT_INTERVAL_SECONDS", 0.01),
                patch.object(surreal_db, "touch_document") as mock_touch,
            ):
                stop = tp.start_pipeline_heartbeat("doc-1")
                deadline = time.monotonic() + 5.0
                while mock_touch.call_count < 1 and time.monotonic() < deadline:
                    time.sleep(0.005)
                stop.set()
        finally:
            var.reset(token)
        self.assertGreaterEqual(mock_touch.call_count, 1)
        # Heartbeat is fenced to the delivery's task name.
        self.assertEqual(mock_touch.call_args.kwargs.get("expected_task"), "task-1")

    def test_expired_deadline_never_beats(self):
        import threading

        from extractor import surreal_db

        var = surreal_db.document_task_name
        token = var.set("")
        real_thread = threading.Thread
        created = []

        def _spy(*args, **kwargs):
            thread = real_thread(*args, **kwargs)
            created.append(thread)
            return thread

        try:
            with (
                patch.object(tp, "_HEARTBEAT_INTERVAL_SECONDS", 0.01),
                patch.object(tp, "_HEARTBEAT_MAX_SECONDS", 0.0),
                patch.object(tp.threading, "Thread", side_effect=_spy),
                patch.object(surreal_db, "touch_document") as mock_touch,
            ):
                stop = tp.start_pipeline_heartbeat("doc-1")
                created[0].join(timeout=5.0)
                stop.set()
        finally:
            var.reset(token)
        mock_touch.assert_not_called()
