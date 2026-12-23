"""Direct tests for extractor.tasks.tasks_pipeline pure helpers."""

from decimal import Decimal
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase

import extractor.tasks.tasks_pipeline as tp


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

        stage2_result = tp.Stage2Result("", "", [], Decimal("0.0"), 0, 0)
        with (
            patch.object(surreal_db, "get_document", return_value=doc),
            patch.object(surreal_db, "get_or_create_system_settings_record", return_value={"selected_model": "auto"}),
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

    def test_unowned_private_doc_uses_isolated_bucket(self):
        self.assertEqual(self._run(self._doc(None))["key"], "refine:unowned:documents:1:h1")

    def test_public_doc_uses_shared_bucket(self):
        doc = self._doc(None)
        doc["is_public"] = True
        self.assertEqual(self._run(doc)["key"], "refine:public:h1")


class Stage2NoneTokenArithmeticTests(SimpleTestCase):
    """Regression pin: present-but-NONE token fields must not TypeError the accumulation.

    Rows predating the schemafull DEFAULT 0 (and restore survivors) can carry
    input_tokens/output_tokens/cost_usd as None. ``doc.get(key, 0)`` returns
    None for those — the default only covers a MISSING key — and None + int
    TypeErrors on every retry, stranding the document in REFINING until the
    reaper burns its retry budget to FAILED with stage-1 spend already sunk.
    """

    def test_none_token_fields_accumulate_without_typeerror(self):
        from decimal import Decimal as _Dec

        from extractor import surreal_db
        from extractor.tasks import tasks_pipeline as tp

        legacy_doc = {
            "id": "documents:1",
            "status": "REFINING",
            "input_tokens": None,
            "output_tokens": None,
            "cost_usd": None,
            "title": "t",
            "author": "a",
            "language": "en",
            "document_type": "PDF",
        }
        captured = {}

        def fake_update(uuid, payload):
            captured["payload"] = payload
            return dict(payload)

        stage2 = tp.Stage2Result("refined", "yaml", [], _Dec("0.001"), 10, 20, True)
        with (
            patch.object(surreal_db, "get_document", return_value=legacy_doc),
            patch.object(tp, "check_pipeline_active", return_value=True),
            patch.object(tp, "_update_doc_metadata"),
            patch.object(surreal_db, "update_document", side_effect=fake_update),
        ):
            tp._persist_stage2_results(legacy_doc, "doc-1", {}, stage2)

        self.assertEqual(captured["payload"]["input_tokens"], 10)
        self.assertEqual(captured["payload"]["output_tokens"], 20)
        self.assertAlmostEqual(float(captured["payload"]["cost_usd"]), 0.001, places=6)

    def test_existing_values_accumulate_on_top(self):
        from decimal import Decimal as _Dec

        from extractor import surreal_db
        from extractor.tasks import tasks_pipeline as tp

        doc = {
            "id": "documents:1",
            "status": "REFINING",
            "input_tokens": 100,
            "output_tokens": 200,
            "cost_usd": 0.5,
            "title": "t",
        }
        captured = {}

        def fake_update(uuid, payload):
            captured["payload"] = payload
            return dict(payload)

        stage2 = tp.Stage2Result("refined", "yaml", [], _Dec("0.25"), 10, 20, True)
        with (
            patch.object(surreal_db, "get_document", return_value=doc),
            patch.object(tp, "check_pipeline_active", return_value=True),
            patch.object(tp, "_update_doc_metadata"),
            patch.object(surreal_db, "update_document", side_effect=fake_update),
        ):
            tp._persist_stage2_results(doc, "doc-1", {}, stage2)

        self.assertEqual(captured["payload"]["input_tokens"], 110)
        self.assertEqual(captured["payload"]["output_tokens"], 220)
        self.assertAlmostEqual(float(captured["payload"]["cost_usd"]), 0.75, places=6)


class RefinementReuseGateTests(SimpleTestCase):
    """A halted refinement (raw-filled tail) must never satisfy the reuse
    gate — length alone cannot distinguish degraded content, so the gate
    consults refinement_complete. Pre-field rows (None) read as complete."""

    def _run(self, doc):
        from extractor import surreal_db

        stage2_result = tp.Stage2Result("", "", [], Decimal("0.0"), 0, 0)
        with (
            patch.object(surreal_db, "get_document", return_value=doc),
            patch.object(surreal_db, "get_or_create_system_settings_record", return_value={"selected_model": "auto"}),
            patch.object(surreal_db, "kv_cache_get", return_value=None),
            patch.object(tp, "_execute_stage2_chunks_refinement", return_value=stage2_result) as mock_exec,
            patch.object(tp, "_persist_stage2_results", return_value=doc),
            patch.object(tp, "parse_yaml_metadata", return_value={}),
        ):
            tp.run_refinement_stage("# md", "doc-1")
        return mock_exec.called

    def _doc(self, refinement_complete):
        return {
            "id": "documents:1",
            "status": "REFINING",
            "file_hash": "h1",
            "uploaded_by_id": "owner-a",
            "refined_markdown": "x" * 500,
            "yaml_metadata": "title: " + "y" * 60,
            "refinement_complete": refinement_complete,
            "title": "t",
            "author": "a",
            "language": "en",
            "document_type": "PDF",
        }

    def test_incomplete_refinement_reruns(self):
        self.assertTrue(self._run(self._doc(False)))

    def test_complete_refinement_reuses(self):
        self.assertFalse(self._run(self._doc(True)))

    def test_missing_field_reads_as_complete(self):
        doc = self._doc(None)
        del doc["refinement_complete"]
        self.assertFalse(self._run(doc))


class Stage2ChunksRefinementYamlTests(SimpleTestCase):
    """YAML metadata must come from the first SUCCESSFUL chunk, not strictly
    chunk index 1 — a failed first-chunk refinement must not discard metadata
    produced by later chunks."""

    def test_yaml_metadata_falls_back_to_later_chunk(self):
        def fake_refine(chunk, model_name=None, *, flex_first=True):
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
            patch.object(tp, "check_pipeline_active", return_value=True),
            patch.object(tp, "run_stage2_editorial_refinement", side_effect=fake_refine),
        ):
            result = tp._execute_stage2_chunks_refinement("# md", "auto", "", "doc-1")

        self.assertEqual(result.yaml_metadata, "title: From Chunk Two")
        self.assertIn("chunk1 text", result.refined_markdown)
        self.assertIn("refined-2", result.refined_markdown)


class Stage2SpendLivenessTests(SimpleTestCase):
    """Paid chunk calls must stop the moment the pipeline is cancelled,
    deleted, or superseded — the persistence fence discards the output either
    way, so continuing refinement is pure spend waste."""

    def test_liveness_abort_stops_remaining_paid_chunks(self):
        active = iter([True, False])

        def fake_refine(chunk, model_name=None, *, flex_first=True):
            return {
                "refined_markdown": f"refined-{chunk}",
                "yaml_metadata": "",
                "qa_dataset": [],
                "cost_usd": 0.01,
                "input_tokens": 1,
                "output_tokens": 1,
            }

        with (
            patch.object(tp, "split_markdown_into_chunks", return_value=["c1", "c2", "c3"]),
            patch.object(tp, "enforce_monthly_budget"),
            patch.object(tp, "check_pipeline_active", side_effect=lambda _doc: next(active)),
            patch.object(tp, "run_stage2_editorial_refinement", side_effect=fake_refine) as mock_refine,
        ):
            result = tp._execute_stage2_chunks_refinement("# md", "auto", "", "doc-1")

        # First chunk refined (paid), then liveness failed — chunks 2 and 3
        # must fall through raw without further provider calls.
        self.assertEqual(mock_refine.call_count, 1)
        self.assertIn("c2", result.refined_markdown)
        self.assertIn("c3", result.refined_markdown)

    def test_partial_refinement_is_not_cached(self):
        def fake_refine(chunk, model_name=None, *, flex_first=True):
            if chunk == "c2":
                raise RuntimeError("provider exploded")
            return {
                "refined_markdown": f"refined-{chunk}",
                "yaml_metadata": "",
                "qa_dataset": [],
                "cost_usd": 0.01,
                "input_tokens": 1,
                "output_tokens": 1,
            }

        with (
            patch.object(tp, "split_markdown_into_chunks", return_value=["c1", "c2"]),
            patch.object(tp, "enforce_monthly_budget"),
            patch.object(tp, "check_pipeline_active", return_value=True),
            patch.object(tp, "run_stage2_editorial_refinement", side_effect=fake_refine),
            patch.object(tp.surreal_db, "kv_cache_set_if_document_exists") as mock_cache,
        ):
            result = tp._execute_stage2_chunks_refinement("# md", "auto", "refine:owner:hash", "doc-1")

        # The degraded result is still produced for this run, but must never
        # be cached — a permanent cache entry would suppress re-refinement.
        self.assertIn("refined-c1", result.refined_markdown)
        mock_cache.assert_not_called()

    def test_complete_refinement_is_cached(self):
        def fake_refine(chunk, model_name=None, *, flex_first=True):
            return {
                "refined_markdown": f"refined-{chunk}",
                "yaml_metadata": "",
                "qa_dataset": [],
                "cost_usd": 0.01,
                "input_tokens": 1,
                "output_tokens": 1,
            }

        with (
            patch.object(tp, "split_markdown_into_chunks", return_value=["c1", "c2"]),
            patch.object(tp, "enforce_monthly_budget"),
            patch.object(tp, "check_pipeline_active", return_value=True),
            patch.object(tp, "run_stage2_editorial_refinement", side_effect=fake_refine),
            # Spend-commitment layer reports fully-committed so the caching
            # gate itself is the behavior under test (the invariant ordering
            # is pinned separately below).
            patch.object(tp, "_read_committed_cost", return_value=Decimal("0.0")),
            patch.object(tp, "_flush_incremental_cost", return_value=True),
            patch.object(tp.surreal_db, "kv_cache_set_if_document_exists") as mock_cache,
        ):
            tp._execute_stage2_chunks_refinement("# md", "auto", "refine:owner:hash", "doc-1")

        mock_cache.assert_called_once()
        # Cost fields no longer ride the cache payload — production-time
        # commitment makes them unnecessary and consuming them double-counts.
        payload = mock_cache.call_args[0][1]
        self.assertNotIn("cost_usd", payload)
        self.assertNotIn("input_tokens", payload)

    def test_cache_skipped_when_spend_uncommitted(self):
        """The ordering invariant: a cache entry may only exist when its
        production spend already committed — a flush failure must skip the
        write or every future hit re-opens the evasion window (#577 review)."""

        def fake_refine(chunk, model_name=None, *, flex_first=True):
            return {
                "refined_markdown": f"refined-{chunk}",
                "yaml_metadata": "",
                "qa_dataset": [],
                "cost_usd": 0.01,
                "input_tokens": 1,
                "output_tokens": 1,
            }

        with (
            patch.object(tp, "split_markdown_into_chunks", return_value=["c1"]),
            patch.object(tp, "enforce_monthly_budget"),
            patch.object(tp, "check_pipeline_active", return_value=True),
            patch.object(tp, "run_stage2_editorial_refinement", side_effect=fake_refine),
            patch.object(tp, "_read_committed_cost", return_value=Decimal("0.0")),
            patch.object(tp, "_flush_incremental_cost", return_value=False),
            patch.object(tp.surreal_db, "kv_cache_set_if_document_exists") as mock_cache,
        ):
            result = tp._execute_stage2_chunks_refinement("# md", "auto", "refine:owner:hash", "doc-1")

        # The refinement itself still completes and returns — only the cache
        # write is suppressed; boundary accounting commits the spend instead.
        self.assertIn("refined-c1", result.refined_markdown)
        mock_cache.assert_not_called()

    def test_rejection_flushes_billed_spend_and_joins_stage_totals(self):
        """Fw (round-1 on #577): an abnormally-terminated chunk still billed
        its tokens — the rejection spend flushes at production time and joins
        the stage cost/token totals, or rejection-shaped inputs evade budget."""
        from extractor.llm.llm_transport import AbnormalFinishError

        def fake_refine(chunk, model_name=None, *, flex_first=True):
            if chunk == "c2":
                raise AbnormalFinishError("truncated", input_tokens=50, output_tokens=900, finish_reason="MAX_TOKENS")
            return {
                "refined_markdown": f"refined-{chunk}",
                "yaml_metadata": "",
                "qa_dataset": [],
                "cost_usd": 0.01,
                "input_tokens": 1,
                "output_tokens": 1,
            }

        flushes = []

        def fake_flush(doc_uuid, delta, run, seq):
            flushes.append((str(doc_uuid), delta, seq))
            return True

        with (
            patch.object(tp, "split_markdown_into_chunks", return_value=["c1", "c2"]),
            patch.object(tp, "enforce_monthly_budget"),
            patch.object(tp, "check_pipeline_active", return_value=True),
            patch.object(tp, "run_stage2_editorial_refinement", side_effect=fake_refine),
            patch.object(tp, "_read_committed_cost", return_value=Decimal("0.0")),
            patch.object(tp, "_flush_incremental_cost", side_effect=fake_flush),
            patch.object(tp, "calculate_gemini_cost", return_value=Decimal("0.02")),
            patch.object(tp.surreal_db, "kv_cache_set_if_document_exists"),
        ):
            result = tp._execute_stage2_chunks_refinement("# md", "auto", "refine:owner:hash", "doc-rj")

        # The rejection cost (0.02) was flushed in addition to the success
        # chunk, and the stage totals include the rejection's spend+tokens.
        rejection_flushes = [f for f in flushes if f[1] == Decimal("0.02")]
        self.assertEqual(len(rejection_flushes), 1, f"rejection spend never flushed: {flushes}")
        self.assertEqual(result.cost_usd, Decimal("0.03"))  # 0.01 success + 0.02 rejection
        self.assertEqual(result.input_tokens, 51)  # 1 success + 50 rejection
        self.assertEqual(result.output_tokens, 901)

    def test_rejection_flush_skipped_when_baseline_unreadable(self):
        """Round-2 on #577 (T5): when the committed-cost baseline is unreadable,
        incremental flushing is disabled for the whole execution — the rejection
        lane must not flush either, because an ambiguous commit has no recovery
        path and the boundary would re-add it. The cost still joins stage totals
        so the boundary records it exactly once."""
        from extractor.llm.llm_transport import AbnormalFinishError

        def fake_refine(chunk, model_name=None, *, flex_first=True):
            raise AbnormalFinishError("truncated", input_tokens=50, output_tokens=900, finish_reason="MAX_TOKENS")

        flushes = []

        def fake_flush(doc_uuid, delta, run, seq):
            flushes.append((str(doc_uuid), delta, seq))
            return True

        with (
            patch.object(tp, "split_markdown_into_chunks", return_value=["c1"]),
            patch.object(tp, "enforce_monthly_budget"),
            patch.object(tp, "check_pipeline_active", return_value=True),
            patch.object(tp, "run_stage2_editorial_refinement", side_effect=fake_refine),
            patch.object(tp, "_read_committed_cost", return_value=None),
            patch.object(tp, "_flush_incremental_cost", side_effect=fake_flush),
            patch.object(tp, "calculate_gemini_cost", return_value=Decimal("0.02")),
            patch.object(tp.surreal_db, "kv_cache_set_if_document_exists"),
        ):
            result = tp._execute_stage2_chunks_refinement("# md", "auto", "refine:owner:hash", "doc-dis")

        self.assertEqual(flushes, [], f"flushing disabled yet rejection flushed: {flushes}")
        # The rejection cost still joins the stage totals so the boundary
        # commits it once — nothing is evaded, nothing is double-counted.
        self.assertEqual(result.cost_usd, Decimal("0.02"))
        self.assertEqual(result.flushed_cost_usd, Decimal("0.0"))

    def test_confirmed_remainder_flush_credited_when_recovery_read_fails(self):
        """Round-2 on #577 (T6): a remainder flush the helper confirms must be
        credited even when the post-flush recovery read fails — otherwise the
        boundary re-adds the committed remainder and double-counts it."""

        def fake_refine(chunk, model_name=None, *, flex_first=True):
            return {
                "refined_markdown": f"refined-{chunk}",
                "yaml_metadata": "",
                "qa_dataset": [],
                "cost_usd": 0.01,
                "input_tokens": 1,
                "output_tokens": 1,
            }

        # First read is the baseline; every recovery read afterwards fails.
        read_results = iter([Decimal("0.0"), None, None, None])

        def fake_flush(doc_uuid, delta, run, seq):
            # Chunk flushes report failure (carrying the remainder into the
            # final flush); the remainder flush commits confirmed.
            return seq == 2

        with (
            patch.object(tp, "split_markdown_into_chunks", return_value=["c1"]),
            patch.object(tp, "enforce_monthly_budget"),
            patch.object(tp, "check_pipeline_active", return_value=True),
            patch.object(tp, "run_stage2_editorial_refinement", side_effect=fake_refine),
            patch.object(tp, "_read_committed_cost", side_effect=lambda *a: next(read_results)),
            patch.object(tp, "_flush_incremental_cost", side_effect=fake_flush),
            patch.object(tp.surreal_db, "kv_cache_set_if_document_exists"),
        ):
            result = tp._execute_stage2_chunks_refinement("# md", "auto", "refine:owner:hash", "doc-rem")

        # The confirmed remainder commit survives the failed recovery reads:
        # the tally must not fall below the genuinely committed spend.
        self.assertEqual(result.flushed_cost_usd, Decimal("0.01"))

    def test_rejection_pricing_prefers_billed_model(self):
        """Round-2 on #577 (T3): a rejection raised inside the model fallback
        carries the model that actually billed it — pricing must use that
        identity, not the requested model."""
        from extractor.llm.llm_transport import AbnormalFinishError

        def fake_refine(chunk, model_name=None, *, flex_first=True):
            raise AbnormalFinishError(
                "truncated",
                input_tokens=50,
                output_tokens=900,
                finish_reason="MAX_TOKENS",
                billed_model="gemini-2.5-flash",
            )

        cost_calls = []

        def fake_cost(model, input_tokens, output_tokens, *, served_flex=False):
            cost_calls.append(model)
            return Decimal("0.02")

        with (
            patch.object(tp, "split_markdown_into_chunks", return_value=["c1"]),
            patch.object(tp, "enforce_monthly_budget"),
            patch.object(tp, "check_pipeline_active", return_value=True),
            patch.object(tp, "run_stage2_editorial_refinement", side_effect=fake_refine),
            patch.object(tp, "_read_committed_cost", return_value=Decimal("0.0")),
            patch.object(tp, "_flush_incremental_cost", return_value=True),
            patch.object(tp, "calculate_gemini_cost", side_effect=fake_cost),
            patch.object(tp.surreal_db, "kv_cache_set_if_document_exists"),
        ):
            tp._execute_stage2_chunks_refinement("# md", "auto", "refine:owner:hash", "doc-bm")

        self.assertIn("gemini-2.5-flash", cost_calls, f"billed model not used for pricing: {cost_calls}")

    def test_cache_written_when_refinement_zero_cost(self):
        """Zero-cost refinements carry no spend to commit — the invariant is
        vacuously satisfied and the cache write proceeds."""

        def fake_refine(chunk, model_name=None, *, flex_first=True):
            return {
                "refined_markdown": f"refined-{chunk}",
                "yaml_metadata": "",
                "qa_dataset": [],
                "cost_usd": 0.0,
                "input_tokens": 0,
                "output_tokens": 0,
            }

        with (
            patch.object(tp, "split_markdown_into_chunks", return_value=["c1"]),
            patch.object(tp, "enforce_monthly_budget"),
            patch.object(tp, "check_pipeline_active", return_value=True),
            patch.object(tp, "run_stage2_editorial_refinement", side_effect=fake_refine),
            patch.object(tp, "_read_committed_cost", return_value=Decimal("0.0")),
            patch.object(tp.surreal_db, "kv_cache_set_if_document_exists") as mock_cache,
        ):
            tp._execute_stage2_chunks_refinement("# md", "auto", "refine:owner:hash", "doc-1")

        mock_cache.assert_called_once()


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


class Stage2AdaptiveFlexTests(SimpleTestCase):
    """Flex latency compounds per chunk against the whole-delivery deadline,
    and incomplete refinements are not cached — a deadline-blown redelivery
    reruns every completed chunk at full price. Once any chunk call degrades
    past the budget signal, remaining chunks must stop probing the
    minutes-scale tier."""

    def _run_loop(self, clock_values):
        calls = []

        def fake_refine(chunk, model_name=None, *, flex_first=True):
            calls.append(flex_first)
            return {
                "refined_markdown": chunk,
                "yaml_metadata": "y",
                "qa_dataset": [],
                "cost_usd": "0.01",
                "input_tokens": 1,
                "output_tokens": 1,
            }

        clock = iter(clock_values)
        with (
            patch.object(tp, "run_stage2_editorial_refinement", side_effect=fake_refine),
            patch.object(tp, "_stage2_chunk_halt_reason", return_value=None),
            patch("time.monotonic", side_effect=lambda: next(clock)),
            patch.object(tp, "split_markdown_into_chunks", return_value=["c1", "c2", "c3", "c4"]),
            patch.object(tp.surreal_db, "kv_cache_set_if_document_exists"),
        ):
            tp._execute_stage2_chunks_refinement("raw", "m", "", "doc-1")
        return calls

    def test_slow_chunk_disables_flex_for_remaining_chunks(self):
        # First chunk: 0 -> 300 (300s wall, beyond the 240s budget)
        calls = self._run_loop([0, 300, 300, 301, 301, 302, 302, 303])
        self.assertEqual(calls, [True, False, False, False])

    def test_fast_chunks_keep_probing_flex(self):
        calls = self._run_loop([0, 10, 10, 11, 11, 12, 12, 13])
        self.assertEqual(calls, [True, True, True, True])

    def test_slow_non_first_chunk_also_disables(self):
        # First chunk fast, second chunk slow — adaptation fires mid-loop
        calls = self._run_loop([0, 10, 10, 400, 400, 401, 401, 402])
        self.assertEqual(calls, [True, True, False, False])


class IncrementalCostFlushTests(TestCase):
    """Round-8 M2: mid-loop cost flushes keep in-flight extraction spend
    visible to the monthly budget gate without double-counting at the
    stage boundary."""

    def setUp(self):
        from django.contrib.auth.models import User

        from extractor.models import SourceDocument

        self.user = User.objects.create_user(username="flushuser", password="pw")
        self.doc = SourceDocument.objects.create(
            uuid="11111111-1111-4111-8111-111111111111",
            original_filename="d.pdf",
            file_hash="flush-hash",
            title="D",
            status="REFINING",
            uploaded_by=self.user,
            cost_usd=1.0,
        )

    def test_flush_increments_atomically_offline(self):
        updated = tp._flush_incremental_cost("11111111-1111-4111-8111-111111111111", Decimal("0.25"))
        self.assertTrue(updated)
        self.doc.refresh_from_db()
        self.assertAlmostEqual(float(self.doc.cost_usd), 1.25)
        tp._flush_incremental_cost("11111111-1111-4111-8111-111111111111", Decimal("0.25"))
        self.doc.refresh_from_db()
        self.assertAlmostEqual(float(self.doc.cost_usd), 1.50)

    def test_flush_missing_row_returns_false_for_remainder_accounting(self):
        self.assertFalse(tp._flush_incremental_cost("no-such-doc", Decimal("0.25")))

    def test_flush_resolves_integer_pk_payload_shape_offline(self):
        """CodeRabbit PRRT_kwDOTRHqtc7H1Gck: offline task payloads key documents
        by Django pk — process_document_task str()s it straight through, so the
        flush receives a digit string. Filtering uuid= with digits raises and
        the broad except silently returned False for every chunk: offline
        flushes never landed. The shared lookup helper resolves either shape."""
        updated = tp._flush_incremental_cost(str(self.doc.id), Decimal("0.25"))
        self.assertTrue(updated)
        self.doc.refresh_from_db()
        self.assertAlmostEqual(float(self.doc.cost_usd), 1.25)

    def test_flush_zero_delta_is_noop_true(self):
        self.assertTrue(tp._flush_incremental_cost("11111111-1111-4111-8111-111111111111", Decimal("0")))
        self.doc.refresh_from_db()
        self.assertAlmostEqual(float(self.doc.cost_usd), 1.0)

    def test_loop_flushes_each_chunk_spend(self):
        """The loop must commit each chunk's cost as it lands — the gate's
        next iteration then sees the spend in the committed snapshot."""
        chunks = ["alpha chunk text", "beta chunk text", "gamma chunk text"]
        per_chunk = Decimal("0.10")

        def fake_refine(chunk, selected_model, flex_first, idx, total):
            return (
                {
                    "refined_markdown": f"refined {idx}",
                    "yaml_metadata": "",
                    "qa_dataset": [],
                    "cost_usd": per_chunk,
                    "input_tokens": 5,
                    "output_tokens": 5,
                },
                flex_first,
            )

        with (
            patch.object(tp, "split_markdown_into_chunks", return_value=chunks),
            patch.object(tp, "_refine_chunk_adaptive", side_effect=fake_refine),
            patch.object(tp, "_stage2_chunk_halt_reason", return_value=None),
        ):
            result = tp._execute_stage2_chunks_refinement("raw md", "auto", "", "11111111-1111-4111-8111-111111111111")

        self.doc.refresh_from_db()
        # 1.0 pre-existing + 3 x 0.10 flushed inline.
        self.assertAlmostEqual(float(self.doc.cost_usd), 1.30)
        self.assertEqual(result.cost_usd, Decimal("0.30"))
        self.assertEqual(result.flushed_cost_usd, Decimal("0.30"))

    def test_unreadable_baseline_disables_incremental_flushing(self):
        """CodeRabbit PRRT_kwDOTRHqtc7H7OjU: when the committed-cost baseline
        cannot be read, the execution must not flush incrementally at all —
        an ambiguous-commit flush would be unrecoverable and the boundary
        write would double-count it. Boundary-only accounting degrades cost
        visibility for one execution but is never wrong."""
        chunks = ["alpha chunk text", "beta chunk text"]
        per_chunk = Decimal("0.10")

        def fake_refine(chunk, selected_model, flex_first, idx, total):
            return (
                {
                    "refined_markdown": f"refined {idx}",
                    "yaml_metadata": "",
                    "qa_dataset": [],
                    "cost_usd": per_chunk,
                    "input_tokens": 5,
                    "output_tokens": 5,
                },
                flex_first,
            )

        with (
            patch.object(tp, "split_markdown_into_chunks", return_value=chunks),
            patch.object(tp, "_refine_chunk_adaptive", side_effect=fake_refine),
            patch.object(tp, "_stage2_chunk_halt_reason", return_value=None),
            patch.object(tp, "_read_committed_cost", return_value=None),
        ):
            result = tp._execute_stage2_chunks_refinement("raw md", "auto", "", "11111111-1111-4111-8111-111111111111")

        self.doc.refresh_from_db()
        # Nothing flushed mid-loop: the row still holds only its pre-stage cost,
        # so the boundary remainder (full stage cost) commits exactly once.
        self.assertAlmostEqual(float(self.doc.cost_usd), 1.0)
        self.assertEqual(result.cost_usd, Decimal("0.20"))
        self.assertEqual(result.flushed_cost_usd, Decimal("0.0"))

    def test_ambiguous_chunk_commit_cannot_double_count_with_blind_recovery(self):
        """Round-3 on #577: a chunk flush that commits but reports failure, with
        EVERY recovery read failing, must still be recorded exactly once — the
        absolute boundary write (baseline + full stage total) recomputes the
        correct total independent of flush verdicts, so neither the remainder
        flush nor the boundary can re-add the ambiguous commit."""
        from extractor.tasks.stage_results import Stage2Result  # noqa: F401

        committed = {"total": Decimal("1.0")}

        def fake_refine(chunk, model_name=None, *, flex_first=True):
            return {
                "refined_markdown": f"refined-{chunk}",
                "yaml_metadata": "",
                "qa_dataset": [],
                "cost_usd": 0.01,
                "input_tokens": 1,
                "output_tokens": 1,
            }

        def fake_flush(doc_uuid, delta, run, seq):
            # Every flush commits its increment against the row truth but
            # reports failure — the maximally adversarial ambiguity: chunk,
            # remainder, all misreported.
            committed["total"] += delta
            return False

        # Baseline read succeeds (1.0); every later recovery read fails.
        read_results = iter([Decimal("1.0"), None, None, None, None, None])

        with (
            patch.object(tp, "split_markdown_into_chunks", return_value=["c1"]),
            patch.object(tp, "enforce_monthly_budget"),
            patch.object(tp, "check_pipeline_active", return_value=True),
            patch.object(tp, "run_stage2_editorial_refinement", side_effect=fake_refine),
            patch.object(tp, "_read_committed_cost", side_effect=lambda *a: next(read_results)),
            patch.object(tp, "_flush_incremental_cost", side_effect=fake_flush),
            patch.object(tp.surreal_db, "kv_cache_set_if_document_exists"),
        ):
            result = tp._execute_stage2_chunks_refinement("# md", "auto", "refine:owner:hash", "doc-amb")

        self.assertEqual(result.cost_usd, Decimal("0.01"))
        self.assertEqual(
            result.baseline_cost_usd,
            Decimal("1.0"),
            "baseline must ride the result so persistence can write absolutely",
        )

        # Persist with the row carrying the ambiguously-committed spend —
        # offline get/update_document hit the ORM row truthfully, so no
        # patching is needed at the persistence layer.
        self.doc.cost_usd = float(committed["total"])
        self.doc.save(update_fields=["cost_usd"])
        parsed = {"title": "D", "author": None, "language": "en", "document_type": "PDF"}
        tp._persist_stage2_results(
            {"doc_uuid": str(self.doc.uuid)},
            str(self.doc.uuid),
            parsed,
            result,
        )
        self.doc.refresh_from_db()
        # baseline(1.0) + total(0.01) — exactly once. The committed-but-
        # misreported flushes inside the row are overwritten, not re-added.
        self.assertAlmostEqual(float(self.doc.cost_usd), 1.01)

    def test_persist_absolute_write_discards_flush_verdict_dependence(self):
        """Round-3 on #577: with a known baseline the boundary write is
        baseline + full stage cost — even when flushed_cost_usd undercounts
        committed spend, the total cannot exceed exactly-once."""
        from extractor.tasks.stage_results import Stage2Result

        stage2_result = Stage2Result(
            refined_markdown="refined body",
            yaml_metadata="",
            qa_dataset=[],
            cost_usd=Decimal("0.30"),
            input_tokens=10,
            output_tokens=10,
            all_refined=True,
            flushed_cost_usd=Decimal("0.0"),
            baseline_cost_usd=Decimal("1.0"),
        )
        # The row carries 0.25 of ambiguously-committed flushes on top of the
        # 1.0 baseline; a verdict-derived write would add 0.30 on top of 1.25.
        self.doc.cost_usd = 1.25
        self.doc.save(update_fields=["cost_usd"])
        parsed = {"title": "D", "author": None, "language": "en", "document_type": "PDF"}
        tp._persist_stage2_results(
            {"doc_uuid": str(self.doc.uuid)},
            str(self.doc.uuid),
            parsed,
            stage2_result,
        )
        self.doc.refresh_from_db()
        self.assertAlmostEqual(float(self.doc.cost_usd), 1.30)

    def test_persist_legacy_increment_when_baseline_unknown(self):
        """Round-3 on #577: without a baseline, flushing was disabled for the
        whole execution — nothing committed mid-stage, so the fresh-read
        increment of the full stage cost remains exactly correct."""
        from extractor.tasks.stage_results import Stage2Result

        stage2_result = Stage2Result(
            refined_markdown="refined body",
            yaml_metadata="",
            qa_dataset=[],
            cost_usd=Decimal("0.30"),
            input_tokens=10,
            output_tokens=10,
            all_refined=True,
            flushed_cost_usd=Decimal("0.0"),
            baseline_cost_usd=None,
        )
        self.doc.cost_usd = 1.0
        self.doc.save(update_fields=["cost_usd"])
        parsed = {"title": "D", "author": None, "language": "en", "document_type": "PDF"}
        tp._persist_stage2_results(
            {"doc_uuid": str(self.doc.uuid)},
            str(self.doc.uuid),
            parsed,
            stage2_result,
        )
        self.doc.refresh_from_db()
        self.assertAlmostEqual(float(self.doc.cost_usd), 1.30)

    def test_persist_adds_only_unflushed_remainder(self):
        """Legacy fallback boundary math (baseline unreadable): flushed chunks
        are already inside the row's cost — adding full stage cost would
        double-count them. Round-3 note: with a known baseline the write is
        absolute instead; this pin covers the baseline-less execution where
        incremental flushing was disabled wholesale."""
        from extractor.tasks.stage_results import Stage2Result

        stage2_result = Stage2Result(
            refined_markdown="refined body",
            yaml_metadata="",
            qa_dataset=[],
            cost_usd=Decimal("0.30"),
            input_tokens=10,
            output_tokens=10,
            all_refined=True,
            flushed_cost_usd=Decimal("0.20"),
        )
        parsed = {"title": "D", "author": None, "language": "en", "document_type": "PDF"}
        with patch.object(tp, "parse_yaml_metadata", return_value=parsed):
            pass  # parse not needed — _persist receives parsed_meta directly
        updated = tp._persist_stage2_results(
            {"doc_uuid": "11111111-1111-4111-8111-111111111111"},
            "11111111-1111-4111-8111-111111111111",
            parsed,
            stage2_result,
        )
        self.doc.refresh_from_db()
        # 1.0 + (0.30 - 0.20) = 1.10 — the flushed 0.20 must not re-add.
        self.assertAlmostEqual(float(self.doc.cost_usd), 1.10)
        self.assertEqual(updated.get("status"), "EMBEDDING")


class RefineCacheCostReattachmentTests(TestCase):
    """Round-9 R9-1: refinement cache hits re-attach the producing execution's
    spend — identical contract to the OCR lane."""

    def test_hit_reattaches_cost_and_tokens(self):
        doc_record = {
            "doc_uuid": "doc-r1",
            "refined_markdown": "",
            "yaml_metadata": "",
            "file_hash": "fh1",
            "title": "T",
            "author": "",
            "language": "",
            "document_type": "pdf",
            "uploaded_by_id": "owner-1",
        }
        cached = {
            "refined_markdown": "# refined",
            "yaml_metadata": "title: T",
            "qa_dataset": [],
            "cost_usd": "0.045",
            "input_tokens": 200,
            "output_tokens": 100,
        }
        captured = {}

        def fake_persist(doc, doc_uuid, parsed_meta, stage2_result):
            captured["cost"] = stage2_result.cost_usd
            captured["it"] = stage2_result.input_tokens
            captured["ot"] = stage2_result.output_tokens
            return doc

        with (
            patch.object(tp.surreal_db, "get_document", return_value=doc_record),
            patch.object(tp.surreal_db, "kv_cache_get", return_value=cached),
            patch.object(
                tp.surreal_db, "get_or_create_system_settings_record", return_value={"selected_model": "auto"}
            ),
            patch.object(tp, "_persist_stage2_results", side_effect=fake_persist),
        ):
            tp.run_refinement_stage("# raw", "doc-r1")

        self.assertEqual(captured["cost"], Decimal("0.0"))
        self.assertEqual(captured["it"], 0)
        self.assertEqual(captured["ot"], 0)
