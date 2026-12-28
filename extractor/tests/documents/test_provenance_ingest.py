import json
from unittest.mock import MagicMock, patch

from django.test import RequestFactory, TestCase, override_settings

from extractor.documents import markdown_compiler
from extractor.gcp import eventarc_gcs
from extractor.llm import llm_stages
from extractor.rag import strict_librarian as rag
from extractor.surreal import surreal_offline_store


class ProvenanceIngestTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        # Isolate the flex lane by default: on a credential-bearing developer
        # machine the unpatched factory builds a real client and the lane fires
        # a live network call before the mocked primary. The two flex-specific
        # pins override this with their own local patch.
        flex_patcher = patch("extractor.llm.llm_stages_anchors._llm.get_vertex_flex_client", return_value=None)
        flex_patcher.start()
        self.addCleanup(flex_patcher.stop)

    def test_extraction_cascades_to_fallback_region_on_model_unavailable(self):
        import json as jsonlib

        mock_response = MagicMock()
        mock_response.text = jsonlib.dumps({"title": "T", "anchors": [{"quote": "q", "page_num": 1}]})
        mock_response.usage_metadata = None

        class ModelNotFoundError(Exception):
            status_code = 404

        primary_client = MagicMock()
        primary_client.models.generate_content.side_effect = ModelNotFoundError("404 NOT_FOUND model was not found")
        fallback_client = MagicMock()
        fallback_client.models.generate_content.return_value = mock_response
        with (
            patch("extractor.llm.llm_stages.get_ocr_vertex_client", return_value=primary_client),
            patch(
                "extractor.llm.llm_stages_anchors._llm.get_vertex_client_for_location",
                return_value=fallback_client,
            ) as mock_loc,
            patch(
                "extractor.llm.llm_stages_anchors._llm.vertex_region_fallback_chain",
                return_value=["asia-southeast1", "europe-west9"],
            ),
        ):
            from extractor.llm.llm_stages_anchors import extract_anchors_from_gcs_uri

            result = extract_anchors_from_gcs_uri(
                "gs://bucket/raw/ephemeral/o/s/f.txt", mime_type="text/plain", doc_slug="s", access_uri="https://x"
            )
        self.assertEqual(result["anchors"][0]["quote"], "q")
        self.assertTrue(mock_loc.called)

    def test_extraction_cascade_never_repeats_the_primary_region(self):
        """The chain's first entry IS the primary region that just failed;
        re-attempting it burns a full doomed API call per extraction."""
        mock_response = MagicMock()
        mock_response.text = json.dumps({"title": "T", "anchors": [{"quote": "q", "page_num": 1}]})
        mock_response.usage_metadata = None

        class ModelNotFoundError(Exception):
            status_code = 404

        primary_client = MagicMock()
        primary_client.models.generate_content.side_effect = ModelNotFoundError("404 NOT_FOUND model was not found")
        fallback_client = MagicMock()
        fallback_client.models.generate_content.return_value = mock_response
        attempted_regions = []

        def client_for(region):
            attempted_regions.append(region)
            return fallback_client

        with (
            patch("extractor.llm.llm_stages.get_ocr_vertex_client", return_value=primary_client),
            patch(
                "extractor.llm.llm_stages_anchors._llm.get_vertex_client_for_location",
                side_effect=client_for,
            ),
            patch(
                "extractor.llm.llm_stages_anchors._llm.vertex_region_fallback_chain",
                return_value=["asia-southeast1", "europe-west9", "europe-west4"],
            ),
            patch(
                "extractor.llm.llm_stages_anchors._llm.primary_vertex_region",
                return_value="asia-southeast1",
            ),
        ):
            from extractor.llm.llm_stages_anchors import extract_anchors_from_gcs_uri

            result = extract_anchors_from_gcs_uri(
                "gs://bucket/raw/ephemeral/o/s/f.txt", mime_type="text/plain", doc_slug="s", access_uri="https://x"
            )
        self.assertEqual(result["anchors"][0]["quote"], "q")
        self.assertNotIn("asia-southeast1", attempted_regions)
        self.assertEqual(attempted_regions, ["europe-west9"])

    def _run_successful_anchor_extraction(self, **overrides):
        """Drive one successful primary-client extraction and return the captured config."""
        import json as jsonlib

        mock_response = MagicMock()
        mock_response.text = jsonlib.dumps({"title": "T", "anchors": [{"quote": "q", "page_num": 1}]})
        mock_response.usage_metadata = None
        primary_client = MagicMock()
        primary_client.models.generate_content.return_value = mock_response
        with (
            patch("extractor.llm.llm_stages.get_ocr_vertex_client", return_value=primary_client),
            override_settings(**overrides),
        ):
            from extractor.llm.llm_stages_anchors import extract_anchors_from_gcs_uri

            extract_anchors_from_gcs_uri(
                "gs://bucket/raw/ephemeral/o/s/f.txt", mime_type="text/plain", doc_slug="s", access_uri="https://x"
            )
        return primary_client.models.generate_content.call_args.kwargs["config"]

    def test_thinking_level_minimal_on_lite_tier(self):
        """Family-aware thinking floor, live-probe evidence 2026-12-20:
        gemini-3.5-flash-lite accepts MINIMAL; lite-tier extraction must
        request it because thinking spend on a bulk path is pure cost."""
        config = self._run_successful_anchor_extraction(
            GEMINI_MODEL_LITE="gemini-3.5-flash-lite", GEMINI_MODEL_PRO="gemini-3.8-flash"
        )
        self.assertEqual(config.thinking_config.thinking_level.name, "MINIMAL")

    def test_thinking_config_absent_in_dense_mode(self):
        """Dense mode intentionally omits the thinking override: dense documents
        are the hard cases where model-native reasoning is the point, and
        suppression would exactly defeat the escalation."""
        import json as jsonlib

        mock_response = MagicMock()
        mock_response.text = jsonlib.dumps({"title": "T", "anchors": [{"quote": "q", "page_num": 1}]})
        mock_response.usage_metadata = None
        primary_client = MagicMock()
        primary_client.models.generate_content.return_value = mock_response
        with (
            patch("extractor.llm.llm_stages.get_ocr_vertex_client", return_value=primary_client),
            override_settings(GEMINI_MODEL_LITE="gemini-3.5-flash-lite", GEMINI_MODEL_PRO="gemini-3.8-flash"),
        ):
            from extractor.llm.llm_stages_anchors import extract_anchors_from_gcs_uri

            extract_anchors_from_gcs_uri(
                "gs://bucket/raw/ephemeral/o/s/f.txt",
                mime_type="text/plain",
                dense_mode=True,
                doc_slug="s",
                access_uri="https://x",
            )
        config = primary_client.models.generate_content.call_args.kwargs["config"]
        self.assertIsNone(config.thinking_config)

    def test_thinking_level_low_floor_for_nonlite_override(self):
        """An env override pointing the lite tier at a 3.8-class model must
        degrade to the family floor LOW rather than request MINIMAL, which
        3.8-flash hard-fails with 400 INVALID_ARGUMENT."""
        config = self._run_successful_anchor_extraction(
            GEMINI_MODEL_LITE="gemini-3.8-flash", GEMINI_MODEL_PRO="gemini-3.8-flash"
        )
        self.assertEqual(config.thinking_config.thinking_level.name, "LOW")

    def test_extraction_flex_lane_leads_and_reports_tier(self):
        """Flex-first ordering pin: the async extraction lane attempts the
        half-price flex tier on the global endpoint before any standard-tier
        traffic, and the served tier propagates into the result for spend
        accounting."""
        import json as jsonlib

        mock_response = MagicMock()
        mock_response.text = jsonlib.dumps({"title": "T", "anchors": [{"quote": "q", "page_num": 1}]})
        flex_usage = MagicMock()
        flex_usage.traffic_type = "ON_DEMAND_FLEX"
        flex_usage.prompt_token_count = 10
        flex_usage.candidates_token_count = 5
        mock_response.usage_metadata = flex_usage

        flex_client = MagicMock()
        flex_client.models.generate_content.return_value = mock_response
        primary_client = MagicMock()
        with (
            patch("extractor.llm.llm_stages.get_ocr_vertex_client", return_value=primary_client),
            patch("extractor.llm.llm_stages_anchors._llm.get_vertex_flex_client", return_value=flex_client),
        ):
            from extractor.llm.llm_stages_anchors import extract_anchors_from_gcs_uri

            result = extract_anchors_from_gcs_uri(
                "gs://bucket/raw/ephemeral/o/s/f.txt", mime_type="text/plain", doc_slug="s", access_uri="https://x"
            )
        self.assertTrue(result.get("served_flex"), "flex-served extraction must report the tier for spend accounting")
        flex_client.models.generate_content.assert_called_once()
        primary_client.models.generate_content.assert_not_called()

    def test_extraction_flex_shedding_cascades_to_standard(self):
        """A shedded flex attempt must not kill the extraction: the standard
        regional path serves exactly as before, at one fast failure's cost."""
        import json as jsonlib

        mock_response = MagicMock()
        mock_response.text = jsonlib.dumps({"title": "T", "anchors": [{"quote": "q", "page_num": 1}]})
        mock_response.usage_metadata = None

        flex_client = MagicMock()
        flex_client.models.generate_content.side_effect = RuntimeError("429 flex capacity shed")
        primary_client = MagicMock()
        primary_client.models.generate_content.return_value = mock_response
        with (
            patch("extractor.llm.llm_stages.get_ocr_vertex_client", return_value=primary_client),
            patch("extractor.llm.llm_stages_anchors._llm.get_vertex_flex_client", return_value=flex_client),
            patch(
                "extractor.llm.llm_stages_anchors._llm.is_cascadable_error",
                return_value=True,
            ),
        ):
            from extractor.llm.llm_stages_anchors import extract_anchors_from_gcs_uri

            result = extract_anchors_from_gcs_uri(
                "gs://bucket/raw/ephemeral/o/s/f.txt", mime_type="text/plain", doc_slug="s", access_uri="https://x"
            )
        self.assertEqual(result["anchors"][0]["quote"], "q")
        self.assertFalse(result.get("served_flex"), "standard-served extraction must not report flex")
        primary_client.models.generate_content.assert_called_once()
        # Shedding must not retry in place: a backoff-retrying flex lane burns
        # the task deadline on a lane designed to be abandoned.
        flex_client.models.generate_content.assert_called_once()

    def test_extraction_flex_authz_failure_falls_through_to_standard(self):
        """A flex-lane permission failure can be flex-specific (project without
        flex access) or independent of the standard path's credentials — it must
        fall through rather than kill an extraction the standard tier can serve.
        Genuine validation failures re-fail fast in the cascade, which owns
        terminality classification."""
        import json as jsonlib

        mock_response = MagicMock()
        mock_response.text = jsonlib.dumps({"title": "T", "anchors": [{"quote": "q", "page_num": 1}]})
        mock_response.usage_metadata = None

        flex_client = MagicMock()
        flex_client.models.generate_content.side_effect = RuntimeError("403 PERMISSION_DENIED")
        primary_client = MagicMock()
        primary_client.models.generate_content.return_value = mock_response
        with (
            patch("extractor.llm.llm_stages.get_ocr_vertex_client", return_value=primary_client),
            patch("extractor.llm.llm_stages_anchors._llm.get_vertex_flex_client", return_value=flex_client),
            patch("extractor.llm.llm_stages_anchors._llm.is_cascadable_error", return_value=False),
        ):
            from extractor.llm.llm_stages_anchors import extract_anchors_from_gcs_uri

            result = extract_anchors_from_gcs_uri(
                "gs://bucket/raw/ephemeral/o/s/f.txt", mime_type="text/plain", doc_slug="s", access_uri="https://x"
            )
        self.assertEqual(result["anchors"][0]["quote"], "q")
        primary_client.models.generate_content.assert_called_once()

    def test_extraction_terminal_error_skips_region_cascade(self):
        class TerminalClientError(Exception):
            status_code = 403

        primary_client = MagicMock()
        primary_client.models.generate_content.side_effect = TerminalClientError("403 PERMISSION_DENIED")
        with (
            patch("extractor.llm.llm_stages.get_ocr_vertex_client", return_value=primary_client),
            patch(
                "extractor.llm.llm_stages_anchors._llm.get_vertex_client_for_location",
            ) as mock_loc,
            patch(
                "extractor.llm.llm_stages_anchors._llm.vertex_region_fallback_chain",
                return_value=["europe-west9"],
            ),
        ):
            from extractor.llm.llm_stages_anchors import extract_anchors_from_gcs_uri

            with self.assertRaises(TerminalClientError):
                extract_anchors_from_gcs_uri(
                    "gs://bucket/raw/ephemeral/o/s/f.txt", mime_type="text/plain", doc_slug="s", access_uri="https://x"
                )
        mock_loc.assert_not_called()

    def test_extraction_raises_last_error_when_all_regions_fail(self):
        class ModelNotFoundError(Exception):
            status_code = 404

        primary_client = MagicMock()
        primary_client.models.generate_content.side_effect = ModelNotFoundError("404 NOT_FOUND model was not found")
        fallback_client = MagicMock()
        fallback_client.models.generate_content.side_effect = ModelNotFoundError("404 NOT_FOUND model was not found")
        with (
            patch("extractor.llm.llm_stages.get_ocr_vertex_client", return_value=primary_client),
            patch(
                "extractor.llm.llm_stages_anchors._llm.get_vertex_client_for_location",
                return_value=fallback_client,
            ),
            patch(
                "extractor.llm.llm_stages_anchors._llm.vertex_region_fallback_chain",
                return_value=["europe-west9", "europe-west4"],
            ),
        ):
            from extractor.llm.llm_stages_anchors import extract_anchors_from_gcs_uri

            with self.assertRaises(ModelNotFoundError) as ctx:
                extract_anchors_from_gcs_uri(
                    "gs://bucket/raw/ephemeral/o/s/f.txt", mime_type="text/plain", doc_slug="s", access_uri="https://x"
                )
        self.assertIn("404", str(ctx.exception))

    def test_anchor_embedding_loop_breaks_gracefully_on_budget_exhaustion(self):
        """Per-call budget fencing: a 200-call embedding loop must stop
        spending when the monthly cap hits mid-flight — without discarding
        the embeddings already completed or failing the digitalization."""
        from extractor.gcp.eventarc_gcs import _attach_anchor_embeddings
        from extractor.llm.llm_gateway import BudgetExceededException

        anchors = [{"quote": f"fact {i}"} for i in range(5)]
        embedded_calls = []

        def fake_embed(text):
            embedded_calls.append(text)
            return [0.1] * 768

        class FakeStages:
            @staticmethod
            def generate_query_embedding(text):
                return fake_embed(text)

        # Budget hits after two successful embedding calls.
        state = {"calls": 0}

        def fake_enforce():
            state["calls"] += 1
            if state["calls"] > 2:
                raise BudgetExceededException("cap")

        with patch("extractor.llm.llm_gateway.enforce_monthly_budget", side_effect=fake_enforce):
            _attach_anchor_embeddings(anchors, FakeStages)

        # Only two embedding calls happened; the loop broke rather than raising.
        self.assertEqual(len(embedded_calls), 2)
        self.assertIn("embedding", anchors[0])
        self.assertIn("embedding", anchors[1])
        self.assertNotIn("embedding", anchors[2])

    def test_anchor_embedding_loop_degrades_on_budget_read_outage(self):
        """Fail-closed budget reads must not propagate past the enhancement leg.

        Regression: enforce_monthly_budget raises RuntimeError (not
        BudgetExceededException) when the spend snapshot is unreadable. The
        anchor extraction has already been paid for at that point, so letting
        the error reach the webhook's retryable 503 re-ran the billed
        extraction on every redelivery for the retention window. The leg must
        degrade instead: stop the pass, mark the remaining anchors pending for
        the healing sweep, and let the provenance write complete exactly once.
        """
        from extractor.gcp.eventarc_gcs import _attach_anchor_embeddings

        anchors = [{"quote": f"fact {i}"} for i in range(4)]
        embedded_calls = []

        class FakeStages:
            @staticmethod
            def generate_query_embedding(text):
                embedded_calls.append(text)
                return [0.1] * 768

        state = {"calls": 0}

        def fake_enforce():
            state["calls"] += 1
            if state["calls"] > 2:
                raise RuntimeError("Monthly spend read is incomplete; failing closed on budget check.")

        with patch("extractor.llm.llm_gateway.enforce_monthly_budget", side_effect=fake_enforce):
            # Must not raise — degradation converts the outage into a pass-stop.
            _attach_anchor_embeddings(anchors, FakeStages)

        # Two embeddings completed before the outage; the rest are pending-marked.
        self.assertEqual(len(embedded_calls), 2)
        self.assertIn("embedding", anchors[0])
        self.assertIn("embedding", anchors[1])
        self.assertNotIn("embedding", anchors[2])
        self.assertTrue(anchors[2].get("embedding_pending"))
        self.assertTrue(anchors[3].get("embedding_pending"))

    def test_embedding_cap_marks_skipped_anchors_pending(self):
        """B1: the cap is a deferral, not permanent vector-invisibility —
        anchors skipped by the ceiling must carry embedding_pending so the
        hourly backfill sweep can find them."""
        from extractor.gcp.eventarc_gcs import MAX_ANCHOR_EMBEDDINGS, _attach_anchor_embeddings

        anchors = [{"quote": f"fact {i}"} for i in range(MAX_ANCHOR_EMBEDDINGS + 3)]

        class FakeStages:
            @staticmethod
            def generate_query_embedding(text):
                return [0.1] * 768

        with patch("extractor.llm.llm_gateway.enforce_monthly_budget", return_value=None):
            _attach_anchor_embeddings(anchors, FakeStages)

        embedded = [a for a in anchors if a.get("embedding")]
        pending = [a for a in anchors if a.get("embedding_pending") is True]
        self.assertEqual(len(embedded), MAX_ANCHOR_EMBEDDINGS)
        self.assertEqual(len(pending), 3)
        # Pending rows are exactly the unembedded ones.
        self.assertTrue(all(not a.get("embedding") for a in pending))

    def test_budget_break_marks_remainder_pending(self):
        """B1: budget exhaustion mid-pass marks the remainder pending too —
        the sweep doubles as budget-exhaustion recovery."""
        from extractor.gcp.eventarc_gcs import _attach_anchor_embeddings
        from extractor.llm.llm_gateway import BudgetExceededException

        anchors = [{"quote": f"fact {i}"} for i in range(4)]

        class FakeStages:
            @staticmethod
            def generate_query_embedding(text):
                return [0.1] * 768

        def fake_enforce():
            raise BudgetExceededException("cap")

        with patch("extractor.llm.llm_gateway.enforce_monthly_budget", side_effect=fake_enforce):
            _attach_anchor_embeddings(anchors, FakeStages)

        self.assertTrue(all(a.get("embedding_pending") is True for a in anchors))
        self.assertTrue(all("embedding" not in a for a in anchors))

    def test_full_pass_marks_nothing_pending(self):
        """A pass that completes under the cap writes no markers."""
        from extractor.gcp.eventarc_gcs import _attach_anchor_embeddings

        anchors = [{"quote": "fact 0"}, {"quote": "fact 1"}]

        class FakeStages:
            @staticmethod
            def generate_query_embedding(text):
                return [0.1] * 768

        with patch("extractor.llm.llm_gateway.enforce_monthly_budget", return_value=None):
            _attach_anchor_embeddings(anchors, FakeStages)

        self.assertTrue(all("embedding_pending" not in a for a in anchors))

    def test_extract_anchors_from_gcs_uri_uses_part_from_uri_and_minimal_thinking(self):
        mock_part = MagicMock()
        mock_response = MagicMock()
        mock_response.text = json.dumps(
            {
                "title": "Cloud Architecture",
                "anchors": [
                    {
                        "quote": "Scale to zero eliminates idle compute spend.",
                        "page_num": 4,
                        "section_heading": "2.1 Cost Model",
                        "start_sec": None,
                        "end_sec": None,
                        "figure_id": None,
                    }
                ],
            }
        )
        mock_response.usage_metadata = MagicMock(prompt_token_count=120, candidates_token_count=45)
        mock_client = MagicMock()
        mock_client.models.generate_content.return_value = mock_response

        with (
            patch.object(llm_stages, "get_ocr_vertex_client", return_value=mock_client),
            patch.object(llm_stages.types.Part, "from_uri", return_value=mock_part) as mock_from_uri,
        ):
            result = llm_stages.extract_anchors_from_gcs_uri(
                "gs://proj-media-korda/raw/ephemeral/u1/doc/file.pdf",
                "application/pdf",
                dense_mode=False,
            )

        mock_from_uri.assert_called_once_with(
            file_uri="gs://proj-media-korda/raw/ephemeral/u1/doc/file.pdf",
            mime_type="application/pdf",
        )
        self.assertEqual(len(result["anchors"]), 1)
        self.assertEqual(result["anchors"][0]["page_num"], 4)
        self.assertEqual(result["anchors"][0]["section_heading"], "2.1 Cost Model")

    def test_strict_librarian_search_returns_verbatim_anchors_zero_llm(self):
        fake_anchors = [
            {
                "anchor_id": "anc-1",
                "source_id": "src-1",
                "doc_slug": "arch-spec",
                "quote": "Cloud Run minInstanceCount must be 0.",
                "page_num": 3,
                "section_heading": "3.1 Scaling",
                "bm25_rank": 1,
                "hnsw_rank": 2,
            }
        ]
        with (
            patch("extractor.surreal_db.search_anchors_hybrid", return_value=fake_anchors),
            patch("extractor.llm.llm_gateway.generate_llm_content_unified") as mock_llm,
        ):
            res = rag.strict_librarian_search("minInstanceCount", owner_id="u1", query_embedding=[0.1] * 768)

        mock_llm.assert_not_called()
        self.assertEqual(len(res["evidence"]), 1)
        self.assertEqual(res["evidence"][0]["quote"], "Cloud Run minInstanceCount must be 0.")
        self.assertEqual(res["evidence"][0]["coord"], "p.3 | 3.1 Scaling")

    def test_markdown_compiler_emits_frontmatter_src_tags_and_splits_under_limit(self):
        crystals = [
            {
                "crystal_id": "cry-1",
                "doc_slug": "arch-spec",
                "title": "Serverless Scaling",
                "summary": "Cloud Run scales to zero when idle.",
                "status": "verified",
                "tags": ["cloud-run", "cost"],
                "anchors": [
                    {
                        "anchor_id": "anc-1",
                        "source_id": "src-1",
                        "quote": "Cloud Run minInstanceCount must be 0.",
                        "page_num": 3,
                        "section_heading": "3.1 Scaling",
                    }
                ],
            },
            {
                "crystal_id": "cry-2",
                "doc_slug": "arch-spec",
                "title": "Storage Lifecycle",
                "summary": "Ephemeral buckets disable soft delete.",
                "status": "verified",
                "tags": ["gcs"],
                "anchors": [
                    {
                        "anchor_id": "anc-2",
                        "source_id": "src-1",
                        "quote": "retentionDurationSeconds = 0.",
                        "page_num": 5,
                        "section_heading": "4.2 GCS",
                    }
                ],
            },
        ]
        bundles = markdown_compiler.compile_markdown_bundles(crystals, bundle_title="KORDA KB", max_words_per_bundle=40)
        self.assertGreaterEqual(len(bundles), 2)
        for bundle in bundles:
            self.assertTrue(bundle.startswith("---\n"))
            self.assertIn("[SRC: src-1 |", bundle)
            self.assertIn("> ", bundle)

    def test_oversized_crystal_split_preserves_markdown_structure(self):
        """Splitting an oversized section must keep line breaks — collapsing all
        whitespace destroys headings, blockquotes, and lists."""
        from extractor.documents.markdown_compiler import _split_oversized_section

        section = "## Heading\n\n- item one\n- item two\n\n> quoted evidence\n" + "word " * 30
        chunks = _split_oversized_section(section, max_words=20)
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertNotIn("## Heading - item", chunk)
        joined = "\n".join(chunks)
        self.assertIn("## Heading", joined)
        self.assertIn("- item one", joined)
        self.assertIn("> quoted evidence", joined)

    def test_crystal_title_newlines_cannot_inject_headings(self):
        from extractor.documents.markdown_compiler import compile_markdown_bundles

        bundles = compile_markdown_bundles(
            [
                {
                    "crystal_id": "c1",
                    "title": "Legit\n## Injected Heading\nmore",
                    "summary": "s",
                    "doc_slug": "d",
                    "anchors": [],
                }
            ]
        )
        body = bundles[0]
        self.assertIn("## Legit ## Injected Heading more", body)
        self.assertNotIn("\n## Injected Heading\n", body)

    def test_format_anchor_coord_tolerates_non_numeric_timestamps(self):
        coord = markdown_compiler.format_anchor_coord(
            {"start_sec": "12.5", "end_sec": "not-a-number", "page_num": 2, "section_heading": "Intro"}
        )
        self.assertIn("p.2", coord)
        self.assertIn("Intro", coord)
        self.assertIn("12.5s", coord)
        self.assertNotIn("nan", coord)
        self.assertEqual(markdown_compiler.format_anchor_coord({"start_sec": True}), "loc:unindexed")
        self.assertEqual(markdown_compiler.format_anchor_coord({}), "loc:unindexed")

    def test_multiline_quote_stays_inside_evidence_list_item(self):
        # A bare "\n> " continuation would restart the blockquote at column 0
        # and break the evidence lines out of the bullet list.
        from extractor.documents.markdown_compiler import _render_crystal_section

        section = _render_crystal_section(
            {
                "title": "C",
                "summary": "s",
                "anchors": [{"source_id": "src-1", "quote": "line one\nline two", "page_num": 1}],
            }
        )
        self.assertIn("  > line one\n  > line two", section)
        self.assertNotIn("\n> line two", section)

    def test_format_anchor_coord_rejects_nonfinite_timestamps(self):
        # float() accepts "nan"/"inf"/overflow strings; they are not valid
        # seconds and must not leak into citation coordinates.
        for bad in ("nan", "inf", "-inf", "1e999"):
            self.assertEqual(markdown_compiler.format_anchor_coord({"start_sec": bad}), "loc:unindexed")
        self.assertIn("12.5s", markdown_compiler.format_anchor_coord({"start_sec": "12.5"}))

    @override_settings(DEBUG=False)
    def test_eventarc_gcs_raw_view_ignores_non_raw_prefix_with_valid_oidc(self):
        payload = json.dumps({"bucket": "b", "name": "exports/out.md"}).encode("utf-8")
        request = self.factory.post("/internal/events/gcs-raw/", data=payload, content_type="application/json")
        view = eventarc_gcs.EventarcGCSRawView()
        with patch.object(eventarc_gcs, "verify_oidc_token", return_value=True):
            resp = view.post(request)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(json.loads(resp.content)["status"], "ignored")

    @override_settings(DEBUG=False, WORKER_URL="https://worker.example.run.app", GS_BUCKET_NAME="korda-media")
    def test_eventarc_gcs_raw_view_verifies_audience_and_digitalizes(self):
        payload = json.dumps(
            {
                "bucket": "korda-media",
                "name": "raw/ephemeral/user-1/arch-spec/doc.pdf",
                "contentType": "application/pdf",
                "generation": "101",
            }
        ).encode("utf-8")
        request = self.factory.post("/internal/events/gcs-raw/", data=payload, content_type="application/json")
        view = eventarc_gcs.EventarcGCSRawView()
        with (
            patch.object(eventarc_gcs, "verify_oidc_token", return_value=True) as mock_oidc,
            patch(
                "extractor.gcp.gcs.generate_v4_signed_url", return_value="https://storage.googleapis.com/signed"
            ) as mock_sign,
            patch("extractor.surreal_db.upsert_source") as mock_upsert,
            patch(
                "extractor.llm.llm_stages.extract_anchors_from_gcs_uri",
                return_value={"title": "Arch Spec", "anchors": [{"quote": "Zero-copy URI."}]},
            ) as mock_extract,
            patch("extractor.surreal_db.create_anchors_with_provenance", return_value=1) as mock_create,
        ):
            resp = view.post(request)
        self.assertEqual(resp.status_code, 200)
        data = json.loads(resp.content)
        self.assertEqual(data["status"], "accepted")
        self.assertEqual(data["anchors_created"], 1)
        self.assertEqual(len(mock_oidc.call_args[0]), 2)
        mock_upsert.assert_called_once()
        mock_sign.assert_called_once_with(
            "gs://korda-media/raw/ephemeral/user-1/arch-spec/doc.pdf",
            generation=101,
            expiration_minutes=45,
            strict=True,
        )
        mock_extract.assert_called_once()
        self.assertEqual(mock_extract.call_args.kwargs["access_uri"], "https://storage.googleapis.com/signed")
        mock_create.assert_called_once()

    def test_eventarc_permanent_validation_failure_ack_drops_without_retry(self):
        # ValueError outcomes derive from immutable object properties, so no
        # redelivery can succeed — the webhook must ack-drop (200) or Pub/Sub
        # loops the poison message for the full 24h subscription retention
        # window (production-verified retry storm, PIPE finding).
        payload = json.dumps(
            {
                "bucket": "korda-media",
                "name": "raw/ephemeral/user-1/bad slug with spaces/doc.pdf",
                "contentType": "application/pdf",
                "generation": "101",
            }
        ).encode("utf-8")
        request = self.factory.post("/internal/events/gcs-raw/", data=payload, content_type="application/json")
        view = eventarc_gcs.EventarcGCSRawView()
        with (
            override_settings(GS_BUCKET_NAME="korda-media"),
            patch.object(eventarc_gcs, "verify_oidc_token", return_value=True),
            patch("extractor.surreal_db.upsert_source") as mock_upsert,
        ):
            resp = view.post(request)
        self.assertEqual(resp.status_code, 200)
        data = json.loads(resp.content)
        self.assertEqual(data["status"], "dropped")
        self.assertEqual(data["reason"], "permanent-validation-failure")
        mock_upsert.assert_not_called()

    def _run_digitalize_with_extraction_failure(self, probe_exists):
        """Drive _digitalize_gcs_object to the extraction boundary with a failing fetch."""
        payload = {
            "bucket": "korda-media",
            "name": "raw/ephemeral/user-1/report/doc.pdf",
            "contentType": "application/pdf",
            "generation": "101",
        }
        blob = MagicMock()
        blob.exists.return_value = probe_exists
        mock_storage_client = MagicMock()
        mock_storage_client.bucket.return_value.blob.return_value = blob
        with (
            patch("extractor.surreal_db.get_source_version_state", return_value=None),
            patch("extractor.llm.llm_gateway.enforce_monthly_budget"),
            patch("extractor.gcp.gcs.generate_v4_signed_url", return_value="https://signed.example/x"),
            patch("extractor.gcp.gcs.get_storage_client", return_value=mock_storage_client),
            patch(
                "extractor.llm.llm_stages.extract_anchors_from_gcs_uri",
                side_effect=RuntimeError("signed URL fetch failed"),
            ),
        ):
            eventarc_gcs._digitalize_gcs_object(payload, "korda-media", "raw/ephemeral/user-1/report/doc.pdf")

    def test_deleted_object_extraction_failure_is_terminal_not_retryable(self):
        # A generation-pinned object deleted before extraction (lifecycle expiry,
        # overwrite) can never be digitalized from the immutable event — the
        # webhook must ack-drop rather than 503-loop the redelivery for the
        # full subscription retention window (SEC-EVENTARC-01).
        with self.assertRaises(eventarc_gcs.ObjectGonePermanentlyError) as ctx:
            self._run_digitalize_with_extraction_failure(probe_exists=False)
        self.assertIsInstance(ctx.exception, ValueError)

    def test_extraction_failure_with_surviving_object_stays_retryable(self):
        with self.assertRaises(RuntimeError):
            self._run_digitalize_with_extraction_failure(probe_exists=True)

    def test_signed_url_lifetime_covers_flex_cascade_envelope(self):
        """The extraction cascade hands the SAME signed reference from the flex
        attempt to the standard fallback. Flex's documented latency envelope
        reaches ~15 minutes, so a 15-minute URL can expire mid-cascade — the
        fallback then cannot fetch the object precisely when flex degradation
        makes it most needed. The eventarc lane must sign with an extended
        lifetime covering the complete single-attempt budget (redeliveries
        re-sign per attempt, keeping the extension scoped)."""
        captured = {}

        def capture_sign(gcs_uri, *, generation=None, expiration_minutes=15, strict=False):
            captured["expiration_minutes"] = expiration_minutes
            return "https://signed.example/x"

        payload = {
            "bucket": "korda-media",
            "name": "raw/ephemeral/user-1/report/doc.pdf",
            "contentType": "application/pdf",
            "generation": "101",
        }
        blob = MagicMock()
        blob.exists.return_value = False
        mock_storage_client = MagicMock()
        mock_storage_client.bucket.return_value.blob.return_value = blob
        with (
            patch("extractor.surreal_db.get_source_version_state", return_value=None),
            patch("extractor.llm.llm_gateway.enforce_monthly_budget"),
            patch("extractor.gcp.gcs.generate_v4_signed_url", side_effect=capture_sign),
            patch("extractor.gcp.gcs.get_storage_client", return_value=mock_storage_client),
            patch(
                "extractor.llm.llm_stages.extract_anchors_from_gcs_uri",
                side_effect=RuntimeError("fetch failed"),
            ),
            self.assertRaises(eventarc_gcs.ObjectGonePermanentlyError),
        ):
            eventarc_gcs._digitalize_gcs_object(payload, "korda-media", "raw/ephemeral/user-1/report/doc.pdf")
        self.assertGreaterEqual(captured["expiration_minutes"], 45)

    def test_inconclusive_deletion_probe_keeps_failure_retryable(self):
        blob = MagicMock()
        blob.exists.side_effect = RuntimeError("probe transport failure")
        mock_storage_client = MagicMock()
        mock_storage_client.bucket.return_value.blob.return_value = blob
        payload = {
            "bucket": "korda-media",
            "name": "raw/ephemeral/user-1/report/doc.pdf",
            "contentType": "application/pdf",
            "generation": "101",
        }
        with (
            patch("extractor.surreal_db.get_source_version_state", return_value=None),
            patch("extractor.llm.llm_gateway.enforce_monthly_budget"),
            patch("extractor.gcp.gcs.generate_v4_signed_url", return_value="https://signed.example/x"),
            patch("extractor.gcp.gcs.get_storage_client", return_value=mock_storage_client),
            patch(
                "extractor.llm.llm_stages.extract_anchors_from_gcs_uri",
                side_effect=RuntimeError("signed URL fetch failed"),
            ),
            self.assertRaises(RuntimeError) as ctx,
        ):
            eventarc_gcs._digitalize_gcs_object(payload, "korda-media", "raw/ephemeral/user-1/report/doc.pdf")
        self.assertNotIsInstance(ctx.exception, eventarc_gcs.ObjectGonePermanentlyError)

    def test_eventarc_generation_parser_rejects_missing_invalid_and_out_of_range_values(self):
        self.assertEqual(eventarc_gcs._parse_object_generation({"generation": "101"}), 101)
        for payload in (
            {},
            {"generation": "0"},
            {"generation": "not-a-number"},
            {"generation": str(9_223_372_036_854_775_808)},
        ):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                eventarc_gcs._parse_object_generation(payload)

    def test_eventarc_deeply_nested_json_rejected_as_invalid_payload(self):
        nesting = 100_000
        request = self.factory.post(
            "/internal/events/gcs-raw/",
            data=("[" * nesting) + ("]" * nesting),
            content_type="application/json",
        )

        payload, _event_type, error_response = eventarc_gcs._parse_eventarc_payload(request)

        self.assertIsNone(payload)
        self.assertEqual(error_response.status_code, 200)
        self.assertEqual(json.loads(error_response.content).get("reason"), "invalid-json-payload")

    def test_eventarc_deeply_nested_pubsub_payload_rejected_as_invalid_envelope(self):
        import base64

        nesting = 100_000
        inner = ("[" * nesting) + ("]" * nesting)
        outer = {"message": {"data": base64.b64encode(inner.encode("utf-8")).decode("ascii")}}
        request = self.factory.post(
            "/internal/events/gcs-raw/", data=json.dumps(outer), content_type="application/json"
        )

        payload, _event_type, error_response = eventarc_gcs._parse_eventarc_payload(request)

        self.assertIsNone(payload)
        self.assertEqual(error_response.status_code, 200)
        self.assertEqual(json.loads(error_response.content).get("reason"), "invalid-envelope")

    def test_eventarc_gcs_raw_view_unwraps_cloudevent_and_pubsub_envelopes(self):
        import base64
        import json

        from django.test import RequestFactory, override_settings

        rf = RequestFactory()
        inner = {
            "bucket": "test-bucket",
            "name": "raw/ephemeral/user1/slug1/doc.pdf",
            "contentType": "application/pdf",
            "generation": "101",
        }
        ce_payload = {"type": "google.cloud.storage.object.v1.finalized", "data": inner}
        pubsub_payload = {"message": {"data": base64.b64encode(json.dumps(inner).encode("utf-8")).decode("ascii")}}

        with (
            override_settings(DEBUG=True, GS_BUCKET_NAME="test-bucket"),
            patch("extractor.gcp.gcs.generate_v4_signed_url", return_value="https://storage.googleapis.com/signed"),
            patch("extractor.llm.llm_stages.extract_anchors_from_gcs_uri", return_value={"anchors": []}),
            patch("extractor.surreal_db.upsert_source", return_value={"source_id": "user1:slug1"}),
        ):
            r1 = eventarc_gcs.EventarcGCSRawView.as_view()(
                rf.post("/internal/events/gcs-raw/", data=json.dumps(ce_payload), content_type="application/json")
            )
            r2 = eventarc_gcs.EventarcGCSRawView.as_view()(
                rf.post("/internal/events/gcs-raw/", data=json.dumps(pubsub_payload), content_type="application/json")
            )
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(json.loads(r1.content)["status"], "accepted")
        self.assertEqual(json.loads(r2.content)["status"], "accepted")

    def test_surreal_check_error_and_last_non_null_result(self):
        from extractor import surreal_db

        with self.assertRaises(RuntimeError):
            surreal_db.check_surreal_error([{"status": "OK", "result": None}, {"status": "ERR", "detail": "boom"}])

        res = surreal_db.last_non_null_result(
            [
                {"status": "OK", "result": None},
                {"status": "OK", "result": {"live_spent": 1.5, "cap": 10.0}},
            ]
        )
        self.assertEqual(res, {"live_spent": 1.5, "cap": 10.0})

    def test_strict_librarian_and_crystal_and_compile_views_offline_roundtrip(self):
        import json
        from types import SimpleNamespace

        from django.test import RequestFactory, override_settings

        from extractor import surreal_db, views
        from extractor.views import view_common

        surreal_offline_store.clear_all()

        rf = RequestFactory()
        user = SimpleNamespace(is_authenticated=True, id=42, username="u42")
        with override_settings(SURREALDB_OFFLINE=True):
            surreal_db.upsert_source(
                surreal_db.SourceUpsert(
                    source_id="42:guide",
                    doc_slug="guide",
                    owner_id="42",
                    title="Guide",
                    mime_type="application/pdf",
                    gcs_uri="gs://b/raw/latest/42/guide/g.pdf",
                    sha256="abc",
                )
            )
            surreal_db.create_anchors_with_provenance(
                surreal_db.AnchorBatchWrite(
                    source_id="42:guide",
                    doc_slug="guide",
                    owner_id="42",
                    anchors=[{"anchor_id": "a1", "quote": "Zero-copy GCS URI extraction", "page_num": 2}],
                )
            )
            with patch.object(view_common, "consume_distributed_rate_limit_slot", return_value=True):
                req_lib = rf.post(
                    "/api/v1/librarian/",
                    data=json.dumps({"query": "Zero-copy GCS"}),
                    content_type="application/json",
                )
                req_lib.user = user
                lib_resp = views.StrictLibrarianAPIView.as_view()(req_lib)
                self.assertEqual(lib_resp.status_code, 200)
                self.assertGreaterEqual(len(json.loads(lib_resp.content)["evidence"]), 1)

                req_crys = rf.post(
                    "/api/v1/crystals/synthesize/",
                    data=json.dumps(
                        {
                            "title": "GCS Zero Copy",
                            "summary": "Avoids bytes copy.",
                            "doc_slug": "guide",
                            "anchor_ids": ["42:guide:a1"],
                        }
                    ),
                    content_type="application/json",
                )
                req_crys.user = user
                crys_resp = views.CrystalSynthesizeAPIView.as_view()(req_crys)
                self.assertEqual(crys_resp.status_code, 200)

                req_comp = rf.get("/api/v1/compile-markdown/?download=1")
                req_comp.user = user
                comp_resp = views.MarkdownCompileAPIView.as_view()(req_comp)
                self.assertEqual(comp_resp.status_code, 200)
                self.assertEqual(comp_resp["X-Content-Type-Options"], "nosniff")
                self.assertIn("GCS Zero Copy", comp_resp.content.decode("utf-8"))

    def test_compiler_splits_oversized_single_crystal(self):
        from extractor.documents.markdown_compiler import compile_markdown_bundles

        long_summary = " ".join(f"word{i}" for i in range(40))
        bundles = compile_markdown_bundles(
            [{"title": "Giant", "summary": long_summary, "doc_slug": "giant", "anchors": []}],
            max_words_per_bundle=15,
        )
        self.assertGreaterEqual(len(bundles), 3)

    def test_eventarc_digitalize_increments_version_and_records_spend(self):
        from django.test import override_settings

        surreal_offline_store.clear_all()
        payload = {
            "bucket": "test-bucket",
            "name": "raw/latest/u99/spec/doc.pdf",
            "contentType": "application/pdf",
            "generation": "101",
            "metadata": {"sha256": "sha-v2"},
        }
        with (
            override_settings(SURREALDB_OFFLINE=True),
            patch("extractor.llm.llm_gateway.enforce_monthly_budget", return_value=None),
            patch("extractor.gcp.eventarc_gcs._record_eventarc_spend") as mock_spend,
            patch("extractor.gcp.gcs.generate_v4_signed_url", return_value="https://storage.googleapis.com/signed"),
            patch(
                "extractor.llm.llm_stages.extract_anchors_from_gcs_uri",
                return_value={
                    "anchors": [{"quote": "v1", "page_num": 1}],
                    "usage": {"input_tokens": 100, "output_tokens": 20, "cost_usd": 0.001},
                },
            ),
        ):
            r1 = eventarc_gcs._digitalize_gcs_object(payload, "test-bucket", "raw/latest/u99/spec/doc.pdf")
            # A retry of the identical object (same gcs_uri + sha256) converges
            # on the existing version; new content is required to bump it.
            # With the equal-generation short-circuit the replay never reaches
            # extraction — the committed anchor batch witnesses completion.
            r2 = eventarc_gcs._digitalize_gcs_object(payload, "test-bucket", "raw/latest/u99/spec/doc.pdf")
            payload_v3 = {**payload, "generation": "102", "metadata": {"sha256": "sha-v3"}}
            r3 = eventarc_gcs._digitalize_gcs_object(payload_v3, "test-bucket", "raw/latest/u99/spec/doc.pdf")
        self.assertEqual(r1["version"], 1)
        self.assertEqual(r2["version"], 1)
        self.assertEqual(r3["version"], 2)
        self.assertEqual(mock_spend.call_count, 2)

    def test_equal_generation_replay_skips_paid_extraction(self):
        """Regression pin: a redelivered event whose generation already committed
        must not re-bill extraction. Pub/Sub duplicates and post-commit ack loss
        redeliver the immutable event; the anchor batch write is transactional,
        so a row at the persisted version witnesses completion end to end."""
        from django.test import override_settings

        surreal_offline_store.clear_all()
        payload = {
            "bucket": "test-bucket",
            "name": "raw/latest/u99/spec/doc.pdf",
            "contentType": "application/pdf",
            "generation": "101",
            "metadata": {"sha256": "sha-v2"},
        }
        with (
            override_settings(SURREALDB_OFFLINE=True),
            patch("extractor.llm.llm_gateway.enforce_monthly_budget", return_value=None),
            patch("extractor.gcp.eventarc_gcs._record_eventarc_spend"),
            patch("extractor.gcp.gcs.generate_v4_signed_url", return_value="https://storage.googleapis.com/signed"),
            patch(
                "extractor.llm.llm_stages.extract_anchors_from_gcs_uri",
                return_value={
                    "anchors": [{"quote": "v1", "page_num": 1}],
                    "usage": {"input_tokens": 100, "output_tokens": 20, "cost_usd": 0.001},
                },
            ) as mock_extract,
        ):
            r1 = eventarc_gcs._digitalize_gcs_object(payload, "test-bucket", "raw/latest/u99/spec/doc.pdf")
            self.assertEqual(mock_extract.call_count, 1)
            r2 = eventarc_gcs._digitalize_gcs_object(payload, "test-bucket", "raw/latest/u99/spec/doc.pdf")
        self.assertEqual(r1["status"], "accepted")
        self.assertEqual(r2["status"], "ignored")
        self.assertEqual(r2["reason"], "already-digitalized")
        self.assertEqual(mock_extract.call_count, 1, "equal-generation replay re-ran the paid extraction")

    def test_equal_generation_replay_without_committed_anchors_still_extracts(self):
        """The complement: when the first delivery died before the anchor write
        (no completion witness), the replay MUST re-extract — the anchors were
        never persisted and skipping would strand the document's provenance."""
        from django.test import override_settings

        surreal_offline_store.clear_all()
        payload = {
            "bucket": "test-bucket",
            "name": "raw/latest/u99/spec/doc.pdf",
            "contentType": "application/pdf",
            "generation": "101",
            "metadata": {"sha256": "sha-v2"},
        }
        extract_retval = {
            "anchors": [{"quote": "v1", "page_num": 1}],
            "usage": {"input_tokens": 100, "output_tokens": 20, "cost_usd": 0.001},
        }
        with (
            override_settings(SURREALDB_OFFLINE=True),
            patch("extractor.llm.llm_gateway.enforce_monthly_budget", return_value=None),
            patch("extractor.gcp.eventarc_gcs._record_eventarc_spend"),
            patch("extractor.gcp.gcs.generate_v4_signed_url", return_value="https://storage.googleapis.com/signed"),
            patch(
                "extractor.llm.llm_stages.extract_anchors_from_gcs_uri",
                return_value=extract_retval,
            ) as mock_extract,
        ):
            # First delivery dies mid-write: the source version state upsert has
            # already committed when the database drops the anchor transaction.
            with (
                patch(
                    "extractor.surreal_db.create_anchors_with_provenance",
                    side_effect=RuntimeError("database connection lost mid-write"),
                ),
                self.assertRaises(RuntimeError),
            ):
                eventarc_gcs._digitalize_gcs_object(payload, "test-bucket", "raw/latest/u99/spec/doc.pdf")
            self.assertEqual(mock_extract.call_count, 1)
            # The replay sees equal generation but no completion witness — the
            # anchors were never persisted — so extraction must run again.
            eventarc_gcs._digitalize_gcs_object(payload, "test-bucket", "raw/latest/u99/spec/doc.pdf")
        self.assertEqual(mock_extract.call_count, 2, "witness-less replay must re-run extraction")

    def test_eventarc_rejected_anchor_batch_logs_warning(self):
        from django.test import override_settings

        surreal_offline_store.clear_all()
        payload = {
            "bucket": "test-bucket",
            "name": "raw/latest/u99/spec/doc.pdf",
            "contentType": "application/pdf",
            "generation": "101",
            "metadata": {"sha256": "sha-v1"},
        }
        with (
            override_settings(SURREALDB_OFFLINE=True),
            patch("extractor.llm.llm_gateway.enforce_monthly_budget", return_value=None),
            patch("extractor.gcp.eventarc_gcs._record_eventarc_spend"),
            patch("extractor.gcp.gcs.generate_v4_signed_url", return_value="https://storage.googleapis.com/signed"),
            patch(
                "extractor.llm.llm_stages.extract_anchors_from_gcs_uri",
                return_value={
                    "anchors": [{"quote": "v1", "page_num": 1}],
                    "usage": {"input_tokens": 100, "output_tokens": 20, "cost_usd": 0.001},
                },
            ),
            # The transactional write rejects the batch and the post-write
            # state shows the source superseded by a newer version — a
            # PERMANENT rejection: acking is correct because redelivery of
            # this content can never win. That must surface as a warning, not
            # silently read as a zero-anchor object.
            patch("extractor.surreal_db.create_anchors_with_provenance", return_value=0),
            patch(
                "extractor.surreal_db.get_source",
                return_value={"source_id": "u99:spec", "version": 99, "status": "active"},
            ),
            self.assertLogs("extractor.gcp.eventarc_gcs", level="WARNING") as captured,
        ):
            eventarc_gcs._digitalize_gcs_object(payload, "test-bucket", "raw/latest/u99/spec/doc.pdf")
        self.assertTrue(any("Anchor batch rejected permanently" in line for line in captured.output), captured.output)

    def test_eventarc_transient_anchor_rejection_raises_retryable(self):
        """A rejection while the source row still shows THIS version active is
        contention, not supersession — the webhook must answer retryable so
        Eventarc redelivers onto the idempotent write; acking would permanently
        strand the document's provenance despite the extraction spend."""
        from django.test import override_settings

        surreal_offline_store.clear_all()
        payload = {
            "bucket": "test-bucket",
            "name": "raw/latest/u99/spec/doc.pdf",
            "contentType": "application/pdf",
            "generation": "101",
            "metadata": {"sha256": "sha-v1"},
        }
        with (
            override_settings(SURREALDB_OFFLINE=True),
            patch("extractor.llm.llm_gateway.enforce_monthly_budget", return_value=None),
            patch("extractor.gcp.eventarc_gcs._record_eventarc_spend"),
            patch("extractor.gcp.gcs.generate_v4_signed_url", return_value="https://storage.googleapis.com/signed"),
            patch(
                "extractor.llm.llm_stages.extract_anchors_from_gcs_uri",
                return_value={
                    "anchors": [{"quote": "v1", "page_num": 1}],
                    "usage": {"input_tokens": 100, "output_tokens": 20, "cost_usd": 0.001},
                },
            ),
            patch("extractor.surreal_db.create_anchors_with_provenance", return_value=0),
            # Offline leg: the post-write state genuinely shows this version
            # active (the upsert just wrote it) — the transient branch must raise.
            self.assertRaises(RuntimeError),
        ):
            eventarc_gcs._digitalize_gcs_object(payload, "test-bucket", "raw/latest/u99/spec/doc.pdf")

    def test_adjudicate_counter_moved_rejection_is_permanent(self):
        """The writer rejects whenever the owner/slug version counter has
        moved past the persisted version — and a same-generation redelivery
        converges back onto the same version, so treating that rejection as
        transient retries until the subscription expires (CodeRabbit review
        on #481). With a sibling version present, the rejection is permanent
        by design either way: superseded by newer content, or the twin
        already persisted the anchors."""
        from django.test import override_settings

        from extractor import surreal_db

        surreal_offline_store.clear_all()
        with override_settings(SURREALDB_OFFLINE=True):
            for sid, ver in (("u99:spec", 1), ("u99:spec-sibling", 2)):
                surreal_db.upsert_source(
                    surreal_db.SourceUpsert(
                        source_id=sid,
                        doc_slug="spec",
                        owner_id="u99",
                        title="Doc",
                        mime_type="application/pdf",
                        gcs_uri="gs://b/raw/latest/u99/spec/doc.pdf",
                        sha256=f"sha-v{ver}",
                        gcs_generation=100 + ver,
                        version=ver,
                    )
                )
            meta = {"source_id": "u99:spec", "owner_id": "u99", "doc_slug": "spec", "gcs_uri": "gs://b/x"}
            # Counter at 2, persisted v1 — permanent: must not raise.
            eventarc_gcs._adjudicate_anchor_rejection(meta, 1, 3)

    def test_adjudicate_same_counter_rejection_is_transient(self):
        """Mirror image: the counter unmoved means genuine contention."""
        from django.test import override_settings

        from extractor import surreal_db

        surreal_offline_store.clear_all()
        with override_settings(SURREALDB_OFFLINE=True):
            surreal_db.upsert_source(
                surreal_db.SourceUpsert(
                    source_id="u99:spec",
                    doc_slug="spec",
                    owner_id="u99",
                    title="Doc",
                    mime_type="application/pdf",
                    gcs_uri="gs://b/raw/latest/u99/spec/doc.pdf",
                    sha256="sha-v1",
                    gcs_generation=101,
                    version=1,
                )
            )
            meta = {"source_id": "u99:spec", "owner_id": "u99", "doc_slug": "spec", "gcs_uri": "gs://b/x"}
            with self.assertRaises(RuntimeError):
                eventarc_gcs._adjudicate_anchor_rejection(meta, 1, 3)

    def test_eventarc_stale_generation_is_acknowledged_without_anchor_writes(self):
        from django.test import override_settings

        from extractor import surreal_db

        surreal_offline_store.clear_all()
        payload = {
            "bucket": "test-bucket",
            "name": "raw/latest/u99/spec/doc.pdf",
            "contentType": "application/pdf",
            "generation": "100",
            "metadata": {"sha256": "sha-old"},
        }
        with override_settings(SURREALDB_OFFLINE=True):
            surreal_db.upsert_source(
                surreal_db.SourceUpsert(
                    source_id="u99:spec",
                    doc_slug="spec",
                    owner_id="u99",
                    title="Doc",
                    mime_type="application/pdf",
                    gcs_uri="gs://test-bucket/raw/latest/u99/spec/doc.pdf",
                    sha256="sha-new",
                    gcs_generation=200,
                    version=2,
                )
            )
            with (
                patch("extractor.llm.llm_gateway.enforce_monthly_budget", return_value=None),
                patch("extractor.gcp.eventarc_gcs._record_eventarc_spend"),
                patch(
                    "extractor.gcp.gcs.generate_v4_signed_url", return_value="https://storage.googleapis.com/signed"
                ) as mock_sign,
                patch(
                    "extractor.llm.llm_stages.extract_anchors_from_gcs_uri",
                    return_value={"anchors": [{"quote": "old object quote"}]},
                ) as mock_extract,
            ):
                result = eventarc_gcs._digitalize_gcs_object(payload, "test-bucket", "raw/latest/u99/spec/doc.pdf")
        self.assertEqual(result["status"], "ignored")
        self.assertEqual(result["reason"], "stale-generation")
        self.assertEqual(result["anchors_created"], 0)
        self.assertEqual(result["version"], 2)
        mock_sign.assert_not_called()
        mock_extract.assert_not_called()
        self.assertEqual(surreal_offline_store.offline_korda_anchors, {})

    @override_settings(DEBUG=True, GS_BUCKET_NAME="korda-media")
    def test_eventarc_budget_exceeded_is_acknowledged_not_retried(self):
        """Budget exhaustion is permanent for the delivery; return 202, not a retryable 5xx."""
        import json

        from extractor.gcp import eventarc_gcs
        from extractor.llm.llm_gateway import BudgetExceededException

        payload = json.dumps(
            {
                "bucket": "korda-media",
                "name": "raw/ephemeral/u1/spec/doc.pdf",
                "contentType": "application/pdf",
                "generation": "101",
            }
        ).encode("utf-8")
        request = self.factory.post("/internal/events/gcs-raw/", data=payload, content_type="application/json")
        with patch(
            "extractor.llm.llm_gateway.enforce_monthly_budget",
            side_effect=BudgetExceededException("cap reached"),
        ):
            resp = eventarc_gcs.EventarcGCSRawView.as_view()(request)
        self.assertEqual(resp.status_code, 202)
        self.assertEqual(json.loads(resp.content)["reason"], "monthly-budget-exceeded")

    @override_settings(DEBUG=False)
    def test_deferred_digitalization_reenqueues_on_budget_exceeded(self):
        """A deferred digitalization task must re-arm itself while the budget is still exhausted."""
        from extractor.gcp import eventarc_gcs
        from extractor.llm.llm_gateway import BudgetExceededException

        task_payload = {
            "bucket": "korda-media",
            "name": "raw/ephemeral/u1/spec/doc.pdf",
            "event": {
                "bucket": "korda-media",
                "name": "raw/ephemeral/u1/spec/doc.pdf",
                "contentType": "application/pdf",
            },
        }
        with (
            patch.object(eventarc_gcs, "_deferred_object_still_exists", return_value=True),
            patch.object(eventarc_gcs, "_digitalize_gcs_object", side_effect=BudgetExceededException("cap")),
            patch("extractor.tasks.cloud_tasks.enqueue") as mock_enqueue,
        ):
            eventarc_gcs.digitalize_gcs_object_task(task_payload)
        mock_enqueue.assert_called_once()
        args, kwargs = mock_enqueue.call_args
        self.assertEqual(args[0], "digitalize_gcs_object")
        self.assertEqual(kwargs["countdown"], eventarc_gcs.DEFERRED_DIGITALIZATION_COUNTDOWN)
        self.assertEqual(args[1]["name"], "raw/ephemeral/u1/spec/doc.pdf")

    @staticmethod
    def _defer_task_payload():
        return {
            "bucket": "korda-media",
            "name": "raw/ephemeral/u1/spec/doc.pdf",
            "event": {"bucket": "korda-media", "name": "raw/ephemeral/u1/spec/doc.pdf"},
        }

    def test_defer_hop_ceiling_ends_chain_terminally(self):
        """R12-A1: a chain that outlives every legitimate window is failing
        deterministically — the ceiling must end it without probing or
        extracting, and must ack rather than burn another attempt budget."""
        from extractor.gcp import eventarc_gcs

        task_payload = {
            "bucket": "korda-media",
            "name": "raw/ephemeral/u1/spec/doc.pdf",
            "event": {
                "bucket": "korda-media",
                "name": "raw/ephemeral/u1/spec/doc.pdf",
                "_defer_hop": eventarc_gcs.MAX_DEFER_HOPS + 1,
            },
        }
        with (
            patch.object(eventarc_gcs, "_deferred_object_still_exists") as mock_probe,
            patch.object(eventarc_gcs, "_digitalize_gcs_object") as mock_extract,
            self.assertLogs("extractor.gcp.eventarc_gcs", level="ERROR") as captured,
        ):
            eventarc_gcs.digitalize_gcs_object_task(task_payload)
        mock_probe.assert_not_called()
        mock_extract.assert_not_called()
        self.assertTrue(any("hop ceiling" in line for line in captured.output), captured.output)

    def test_corrupt_defer_hop_drops_terminally(self):
        # EVENTARC-F4: an unparseable _defer_hop crashed the parse outside
        # every classification ladder, burning the queue's full attempt
        # budget on an immutable poison payload. The drop is terminal —
        # the payload can never become valid.
        from extractor.gcp import eventarc_gcs

        task_payload = {
            "bucket": "korda-media",
            "name": "raw/ephemeral/u1/spec/doc.pdf",
            "event": {
                "bucket": "korda-media",
                "name": "raw/ephemeral/u1/spec/doc.pdf",
                "_defer_hop": {"corrupt": "shape"},
            },
        }
        with (
            patch.object(eventarc_gcs, "_deferred_object_still_exists") as mock_probe,
            patch.object(eventarc_gcs, "_digitalize_gcs_object") as mock_extract,
            self.assertLogs("extractor.gcp.eventarc_gcs", level="ERROR") as captured,
        ):
            eventarc_gcs.digitalize_gcs_object_task(task_payload)
        mock_probe.assert_not_called()
        mock_extract.assert_not_called()
        self.assertTrue(any("unparseable _defer_hop" in line for line in captured.output), captured.output)

    def test_non_finite_store_version_raises_terminal_value_error(self):
        # EVENTARC-F1: non-finite or corrupt numeric store state must enter
        # the terminal ValueError vocabulary — the immutable event can never
        # change the corrupt row, so redelivery would re-bill extraction
        # forever against it. Production already observed +inf aggregation
        # output once; the shape is not theoretical.
        from extractor.surreal.surreal_provenance_sources import _source_version_state

        corrupt = {"source_id": "source:x", "version": float("inf"), "gcs_generation": 5}
        with self.assertRaises(ValueError):
            _source_version_state(corrupt)

        type_corrupt = {"source_id": "source:x", "version": {"nested": "dict"}}
        with self.assertRaises(ValueError):
            _source_version_state(type_corrupt)

    def test_adjudication_read_failure_degrades_transient(self):
        # EVENTARC-F3: a failed adjudication read must never produce a
        # stronger terminality than the rejection itself warrants — the
        # retryable path converges idempotently while acking would lose
        # provenance despite committed spend.
        from extractor.gcp import eventarc_gcs

        meta = {
            "source_id": "source:x",
            "owner_id": "u1",
            "doc_slug": "doc",
            "gcs_uri": "gs://b/o",
        }
        with (
            patch("extractor.surreal_db.get_source", side_effect=RuntimeError("read blew up")),
            patch("extractor.surreal_db.get_source_version_counter", return_value=1),
            self.assertRaises(RuntimeError) as ctx,
        ):
            eventarc_gcs._adjudicate_anchor_rejection(meta, persisted_version=1, extracted_count=3)
        self.assertIn("contention", str(ctx.exception))

    @override_settings(DEBUG=True)
    def test_debug_defer_drop_warns_instead_of_silence(self):
        """R11-T6: the offline DEBUG drop is correct (no Cloud Tasks transport)
        but must not be silent — the developer otherwise watches a deferred
        object never digitalize with no signal as to why."""
        from extractor.gcp import eventarc_gcs

        with self.assertLogs("extractor.gcp.eventarc_gcs", level="WARNING") as captured:
            eventarc_gcs._defer_digitalization({}, "korda-media", "raw/ephemeral/u1/spec/doc.pdf")
        self.assertTrue(any("cannot re-arm offline" in line for line in captured.output), captured.output)

    @override_settings(DEBUG=False)
    def test_deferred_failure_classification_drives_insurance_rearm(self):
        """R11-T1: a non-terminal failure must mint the successor hop as insurance
        before propagating — without it, queue-retry exhaustion strands the object
        permanently (no dead-letter queue exists) — while terminal classifications
        must never re-arm, since a ValueError object cannot become valid."""
        for exc, expect_enqueue, expect_raise in (
            (RuntimeError("surreal outage"), True, True),
            (ValueError("invalid metadata"), False, False),
        ):
            with self.subTest(failure=type(exc).__name__):
                with (
                    patch.object(eventarc_gcs, "_deferred_object_still_exists", return_value=True),
                    patch.object(eventarc_gcs, "_digitalize_gcs_object", side_effect=exc),
                    patch("extractor.tasks.cloud_tasks.enqueue") as mock_enqueue,
                ):
                    if expect_raise:
                        with self.assertRaises(RuntimeError):
                            eventarc_gcs.digitalize_gcs_object_task(self._defer_task_payload())
                    else:
                        eventarc_gcs.digitalize_gcs_object_task(self._defer_task_payload())
                if expect_enqueue:
                    mock_enqueue.assert_called_once()
                    args, kwargs = mock_enqueue.call_args
                    self.assertEqual(args[0], "digitalize_gcs_object")
                    self.assertEqual(kwargs["countdown"], eventarc_gcs.DEFERRED_DIGITALIZATION_COUNTDOWN)
                else:
                    mock_enqueue.assert_not_called()

    @override_settings(DEBUG=False)
    def test_deferred_digitalization_drops_permanent_event_error(self):
        """Permanent validation failures must not consume Cloud Tasks retries forever."""
        task_payload = {
            "bucket": "korda-media",
            "name": "raw/ephemeral/u1/spec/doc.pdf",
            "event": {"bucket": "korda-media", "name": "raw/ephemeral/u1/spec/doc.pdf"},
        }
        with (
            patch.object(eventarc_gcs, "_deferred_object_still_exists", return_value=True),
            patch.object(eventarc_gcs, "_digitalize_gcs_object", side_effect=ValueError("invalid metadata")),
        ):
            eventarc_gcs.digitalize_gcs_object_task(task_payload)

    @override_settings(DEBUG=False)
    def test_deferred_digitalization_drops_invalid_payload(self):

        with patch.object(eventarc_gcs, "_digitalize_gcs_object") as mock_digitalize:
            eventarc_gcs.digitalize_gcs_object_task({"bucket": "", "name": "", "event": None})
        mock_digitalize.assert_not_called()

    @override_settings(DEBUG=False)
    def test_deferred_digitalization_ends_chain_when_object_deleted(self):
        """Once the pinned generation is lifecycle-deleted the defer chain must end:
        no digitalization attempt and no re-enqueue, even while budget stays exhausted."""
        from extractor.gcp import eventarc_gcs
        from extractor.llm.llm_gateway import BudgetExceededException

        task_payload = {
            "bucket": "korda-media",
            "name": "raw/ephemeral/u1/spec/doc.pdf",
            "event": {"bucket": "korda-media", "name": "raw/ephemeral/u1/spec/doc.pdf", "generation": "42"},
        }
        with (
            patch.object(eventarc_gcs, "_deferred_object_still_exists", return_value=False),
            patch.object(
                eventarc_gcs, "_digitalize_gcs_object", side_effect=BudgetExceededException("cap")
            ) as mock_digitalize,
            patch("extractor.tasks.cloud_tasks.enqueue") as mock_enqueue,
        ):
            eventarc_gcs.digitalize_gcs_object_task(task_payload)
        mock_digitalize.assert_not_called()
        mock_enqueue.assert_not_called()

    def test_existence_probe_pins_generation(self):
        """The probe must check the generation the deferred task pinned, not the live object."""
        from extractor.gcp import eventarc_gcs

        with patch("extractor.gcp.gcs.get_storage_client") as mock_client_factory:
            mock_blob = mock_client_factory.return_value.bucket.return_value.blob.return_value
            mock_blob.exists.return_value = True
            result = eventarc_gcs._deferred_object_still_exists("b", "o", {"generation": "12345"})
        self.assertTrue(result)
        _, kwargs = mock_client_factory.return_value.bucket.return_value.blob.call_args
        self.assertEqual(kwargs.get("generation"), 12345)

    def test_existence_probe_error_proceeds_with_normal_flow(self):
        """An inconclusive probe must not silently drop legitimate deferred work."""
        from extractor.gcp import eventarc_gcs

        with patch("extractor.gcp.gcs.get_storage_client", side_effect=RuntimeError("gcs outage")):
            self.assertTrue(eventarc_gcs._deferred_object_still_exists("b", "o", {"generation": "1"}))

    def test_existence_probe_handles_missing_generation(self):
        """Payloads without a valid generation fall back to a plain existence check."""
        from extractor.gcp import eventarc_gcs

        with patch("extractor.gcp.gcs.get_storage_client") as mock_client_factory:
            mock_blob = mock_client_factory.return_value.bucket.return_value.blob.return_value
            mock_blob.exists.return_value = False
            result = eventarc_gcs._deferred_object_still_exists("b", "o", {})
        self.assertFalse(result)
        _, kwargs = mock_client_factory.return_value.bucket.return_value.blob.call_args
        self.assertNotIn("generation", kwargs)


class PurgeTombstoneTerminalityTests(TestCase):
    """OA-2 regression pins: a purged source must never be reactivated by an
    equal-or-older generation delivery."""

    def _payload(self, generation: str) -> dict:
        return {
            "bucket": "test-bucket",
            "name": "raw/latest/u99/spec/doc.pdf",
            "contentType": "application/pdf",
            "generation": generation,
            "metadata": {"sha256": "sha-v2"},
        }

    def _extract_retval(self) -> dict:
        return {
            "anchors": [{"quote": "v1", "page_num": 1}],
            "usage": {"input_tokens": 100, "output_tokens": 20, "cost_usd": 0.001},
        }

    def _patched_delivery(self):
        """Shared patch surface for offline eventarc delivery pins: budget gate,
        spend recording, signed-URL generation, and the extraction provider leg."""
        import contextlib

        @contextlib.contextmanager
        def _ctx():
            with (
                override_settings(SURREALDB_OFFLINE=True),
                patch("extractor.llm.llm_gateway.enforce_monthly_budget", return_value=None),
                patch("extractor.gcp.eventarc_gcs._record_eventarc_spend"),
                patch("extractor.gcp.gcs.generate_v4_signed_url", return_value="https://storage.googleapis.com/signed"),
                patch(
                    "extractor.llm.llm_stages.extract_anchors_from_gcs_uri",
                    return_value=self._extract_retval(),
                ) as mock_extract,
            ):
                yield mock_extract

        return _ctx()

    def test_purged_source_equal_generation_terminates_before_extraction(self):
        """A redelivery against a purge-tombstoned source at equal generation is
        guaranteed to fail extraction — the pinned generation is gone and GCS
        generations never recur. The delivery must terminate before burning the
        signing + provider round-trip."""
        surreal_offline_store.clear_all()
        with self._patched_delivery() as mock_extract:
            payload = self._payload("101")
            r1 = eventarc_gcs._digitalize_gcs_object(payload, "test-bucket", "raw/latest/u99/spec/doc.pdf")
            self.assertEqual(r1["status"], "accepted")
            # Purge the source — object deleted, tombstone written.
            source_row = surreal_offline_store.offline_korda_sources[
                next(iter(surreal_offline_store.offline_korda_sources))
            ]
            source_row["gcs_status"] = "purged"
            source_row["gcs_uri"] = ""
            mock_extract.reset_mock()
            # Clear the completion witness so the replay short-circuit cannot
            # mask the purge-terminal leg: this pin must discriminate on the
            # tombstone predicate itself.
            surreal_offline_store.offline_korda_anchors.clear()
            r2 = eventarc_gcs._digitalize_gcs_object(payload, "test-bucket", "raw/latest/u99/spec/doc.pdf")
        self.assertEqual(r2["status"], "ignored")
        self.assertEqual(r2["reason"], "purged-tombstoned")
        mock_extract.assert_not_called()

    def test_purged_source_strictly_newer_generation_reactivates(self):
        """The escape hatch that makes tombstoning non-destructive: a genuine
        re-upload produces a strictly newer generation and must reactivate."""
        surreal_offline_store.clear_all()
        with self._patched_delivery() as mock_extract:
            r1 = eventarc_gcs._digitalize_gcs_object(self._payload("101"), "test-bucket", "raw/latest/u99/spec/doc.pdf")
            self.assertEqual(r1["status"], "accepted")
            source_key = next(iter(surreal_offline_store.offline_korda_sources))
            source_row = surreal_offline_store.offline_korda_sources[source_key]
            source_row["gcs_status"] = "purged"
            source_row["gcs_uri"] = ""
            mock_extract.reset_mock()
            r2 = eventarc_gcs._digitalize_gcs_object(self._payload("102"), "test-bucket", "raw/latest/u99/spec/doc.pdf")
        self.assertEqual(r2["status"], "accepted")
        self.assertEqual(mock_extract.call_count, 1)
        reactivated = surreal_offline_store.offline_korda_sources[source_key]
        self.assertEqual(reactivated["gcs_status"], "active")
        self.assertNotEqual(reactivated["gcs_uri"], "")

    def test_mid_flight_purge_race_does_not_reactivate_or_allocate(self):
        """The core OA-2 race: extraction succeeds at T1 (object existed), the
        purge lands at T2, and the upsert runs at T3. Without suppression the
        row reactivates — gcs_uri restored, fresh version allocated — for an
        asset that no longer exists, and every reconciliation sweep re-tombstones
        it in a flap loop with version inflation. The upsert must return the
        tombstone unchanged while the anchors still write as legitimate evidence
        (the extraction genuinely happened)."""
        from extractor import surreal_db

        surreal_offline_store.clear_all()
        purge_during_upsert = {"fired": False}
        real_upsert = surreal_db.upsert_source_version_state

        def purge_then_upsert(source_upsert):
            # T2: purge lands after extraction (T1) but before the upsert (T3).
            source_key = next(iter(surreal_offline_store.offline_korda_sources), None)
            if source_key is not None and not purge_during_upsert["fired"]:
                purge_during_upsert["fired"] = True
                row = surreal_offline_store.offline_korda_sources[source_key]
                row["gcs_status"] = "purged"
                row["gcs_uri"] = ""
            return real_upsert(source_upsert)

        with self._patched_delivery():
            # Seed the row at generation 101 via a completed first delivery —
            # the suppressible W1 window requires incoming == stored generation
            # (newer-generation races are the resigned residual: generation
            # comparison cannot distinguish them from legitimate re-uploads,
            # and the sweep self-heals them exactly as it does in the normal
            # non-tombstoned flow).
            r0 = eventarc_gcs._digitalize_gcs_object(self._payload("101"), "test-bucket", "raw/latest/u99/spec/doc.pdf")
            self.assertEqual(r0["status"], "accepted")
            source_key = next(iter(surreal_offline_store.offline_korda_sources))
            pre_purge_version = surreal_offline_store.offline_korda_sources[source_key]["version"]
            # Clear the completion witness: the redelivery must reach extraction
            # so the purge lands inside the in-flight window. (A committed batch
            # would short-circuit before spend — the F1 path, not this race.)
            surreal_offline_store.offline_korda_anchors.clear()
            with patch("extractor.surreal_db.upsert_source_version_state", side_effect=purge_then_upsert):
                r1 = eventarc_gcs._digitalize_gcs_object(
                    self._payload("101"), "test-bucket", "raw/latest/u99/spec/doc.pdf"
                )
        row = surreal_offline_store.offline_korda_sources[source_key]
        self.assertEqual(row["gcs_status"], "purged", "mid-flight purge was reactivated by the racing upsert")
        self.assertEqual(row["gcs_uri"], "", "racing upsert restored the purged object URI")
        self.assertEqual(row["version"], pre_purge_version, "racing upsert allocated a fresh version")
        # The extraction evidence is genuine but must NOT write: fresh anchors
        # post-purge re-fire the supersession cascade and crystal downgrade over
        # a row the tombstone deliberately only preserves pre-purge evidence
        # for. The post-upsert tombstone re-check terminates the delivery first.
        self.assertEqual(r1["status"], "ignored")
        self.assertEqual(r1["reason"], "purged-tombstoned")
        self.assertEqual(len(surreal_offline_store.offline_korda_anchors), 0, "anchors written over a purge tombstone")


class SourceIdNamespacingTests(TestCase):
    """_namespaced_source_id must keep every caller-influenced id inside the owner's namespace."""

    def test_bare_slug_is_namespaced(self):
        # A source_id equal to doc_slug previously bypassed prefixing, keying
        # the provenance record globally and colliding across owners.
        self.assertEqual(
            eventarc_gcs._namespaced_source_id("mydoc", "ownerA", "mydoc"),
            "ownerA:mydoc",
        )

    def test_foreign_prefixed_id_is_namespaced(self):
        self.assertEqual(
            eventarc_gcs._namespaced_source_id("ownerB:mydoc", "ownerA", "mydoc"),
            "ownerA:ownerB:mydoc",
        )

    def test_own_prefixed_id_is_unchanged(self):
        self.assertEqual(
            eventarc_gcs._namespaced_source_id("ownerA:custom", "ownerA", "mydoc"),
            "ownerA:custom",
        )

    def test_missing_id_defaults_to_owner_slug(self):
        self.assertEqual(
            eventarc_gcs._namespaced_source_id(None, "ownerA", "mydoc"),
            "ownerA:mydoc",
        )


class AnchorEnvelopeUnwrapTests(TestCase):
    """The model wraps the extraction object in a single-element array for
    some content classes — the parser must unwrap rather than discard."""

    def test_single_element_array_envelope_is_unwrapped(self):
        from extractor.llm.llm_stages_anchors import _parse_anchor_extraction_response

        mock_response = MagicMock()
        mock_response.text = json.dumps(
            [
                {
                    "title": "KORDA Pipeline",
                    "anchors": [{"quote": "Water boils at 100 degrees Celsius.", "page_num": None}],
                }
            ]
        )
        mock_response.usage_metadata = None
        result = _parse_anchor_extraction_response(mock_response, "m", "slug", "gs://x")
        self.assertEqual(len(result["anchors"]), 1)
        self.assertIn("Water boils", result["anchors"][0]["quote"])

    def test_multi_element_array_is_not_unwrapped(self):
        from extractor.llm.llm_stages_anchors import _parse_anchor_extraction_response

        mock_response = MagicMock()
        mock_response.text = json.dumps([{"title": "a"}, {"title": "b"}])
        mock_response.usage_metadata = None
        result = _parse_anchor_extraction_response(mock_response, "m", "slug", "gs://x")
        self.assertEqual(result["anchors"], [])


class SourceVersionAllocationTests(TestCase):
    """Regression pins for the empty-aggregation infinity defect: production
    yielded +/-inf from math::max over a versionless table, exploding int()
    and making first-ever digitalization impossible for any owner/slug."""

    def test_infinite_max_ver_collapses_to_initial_version(self):
        from extractor.surreal import surreal_provenance_sources

        with (
            patch.object(surreal_provenance_sources, "is_offline", return_value=False),
            patch("extractor.surreal_db.run", return_value=[[{"max_ver": float("inf")}]]),
            patch("extractor.surreal_db.first_result", side_effect=lambda rows: rows[0] if rows else []),
        ):
            result = surreal_provenance_sources.get_next_source_version("owner", "slug")
        self.assertEqual(result, 1)

    def test_negative_infinite_max_ver_collapses_to_initial_version(self):
        from extractor.surreal import surreal_provenance_sources

        with (
            patch.object(surreal_provenance_sources, "is_offline", return_value=False),
            patch("extractor.surreal_db.run", return_value=[[{"max_ver": float("-inf")}]]),
            patch("extractor.surreal_db.first_result", side_effect=lambda rows: rows[0] if rows else []),
        ):
            result = surreal_provenance_sources.get_next_source_version("owner", "slug")
        self.assertEqual(result, 1)

    def test_finite_max_ver_increments(self):
        from extractor.surreal import surreal_provenance_sources

        with (
            patch.object(surreal_provenance_sources, "is_offline", return_value=False),
            patch("extractor.surreal_db.run", return_value=[[{"max_ver": 4}]]),
            patch("extractor.surreal_db.first_result", side_effect=lambda rows: rows[0] if rows else []),
        ):
            result = surreal_provenance_sources.get_next_source_version("owner", "slug")
        self.assertEqual(result, 5)


class EventarcSentryEnrichmentTests(TestCase):
    """Regression pins: the inline Eventarc digitalization path — the proven
    highest-frequency error source in production (AETHEROMNI-M at culprit
    /internal/events/gcs-raw/) — must enrich the Sentry scope with the object
    owner's opaque id so per-tenant blast radius is visible on extraction
    failures. Both the webhook leg and the deferred Cloud Tasks leg funnel
    through _digitalize_gcs_object, so the single point covers both.
    """

    def test_digitalize_enriches_sentry_scope_with_owner(self):
        from django.test import override_settings

        surreal_offline_store.clear_all()
        payload = {
            "bucket": "test-bucket",
            "name": "raw/latest/u99/spec/doc.pdf",
            "contentType": "application/pdf",
            "generation": "101",
            "metadata": {"sha256": "sha-v1"},
        }
        with (
            override_settings(SURREALDB_OFFLINE=True),
            patch("extractor.llm.llm_gateway.enforce_monthly_budget", return_value=None),
            patch("extractor.gcp.eventarc_gcs._record_eventarc_spend"),
            patch("extractor.gcp.gcs.generate_v4_signed_url", return_value="https://storage.googleapis.com/signed"),
            patch(
                "extractor.llm.llm_stages.extract_anchors_from_gcs_uri",
                return_value={
                    "anchors": [{"quote": "v1", "page_num": 1}],
                    "usage": {"input_tokens": 100, "output_tokens": 20, "cost_usd": 0.001},
                },
            ),
            patch("core.sentry_scope.enrich_sentry_user_scope") as mock_enrich,
        ):
            eventarc_gcs._digitalize_gcs_object(payload, "test-bucket", "raw/latest/u99/spec/doc.pdf")
        mock_enrich.assert_called_once_with("u99")

    def test_digitalize_enriches_before_extraction_failure(self):
        """The enrichment must fire even when extraction itself raises — that
        ordering is the entire point: the error path is what needs identity."""
        from django.test import override_settings

        surreal_offline_store.clear_all()
        payload = {
            "bucket": "test-bucket",
            "name": "raw/latest/u42/spec/doc.pdf",
            "contentType": "application/pdf",
            "generation": "101",
            "metadata": {"sha256": "sha-v1"},
        }
        with (
            override_settings(SURREALDB_OFFLINE=True),
            patch("extractor.llm.llm_gateway.enforce_monthly_budget", return_value=None),
            patch("extractor.gcp.eventarc_gcs._record_eventarc_spend"),
            patch("extractor.gcp.gcs.generate_v4_signed_url", return_value="https://storage.googleapis.com/signed"),
            patch(
                "extractor.llm.llm_stages.extract_anchors_from_gcs_uri",
                side_effect=RuntimeError("model unavailable in region"),
            ),
            patch("extractor.gcp.eventarc_gcs._pinned_generation_missing", return_value=False),
            patch("core.sentry_scope.enrich_sentry_user_scope") as mock_enrich,
            self.assertRaises(RuntimeError),
        ):
            eventarc_gcs._digitalize_gcs_object(payload, "test-bucket", "raw/latest/u42/spec/doc.pdf")
        mock_enrich.assert_called_once_with("u42")


class AbnormalFinishBoundaryTests(TestCase):
    """Round-2 on #577 (T1): an input-deterministic abnormal finish must
    classify terminally at both Eventarc boundaries with its billed spend
    recorded — the pre-fix shape retried the poison delivery for the full
    retention window, rebilling the same doomed generation with every NACK."""

    def _rejection(self):
        from extractor.llm.llm_transport import AbnormalFinishError

        return AbnormalFinishError(
            "truncated",
            input_tokens=100,
            output_tokens=1500,
            finish_reason="MAX_TOKENS",
            served_flex=True,
            billed_model="gemini-2.5-flash-lite",
        )

    def test_webhook_ack_drops_abnormal_finish_and_records_spend(self):
        recorded = []

        def fake_record(model, input_tokens, output_tokens, served_flex=False):
            recorded.append((model, input_tokens, output_tokens, served_flex))

        with (
            patch.object(eventarc_gcs, "_extract_pinned_generation", side_effect=self._rejection()),
            patch.object(eventarc_gcs, "_record_eventarc_spend", side_effect=fake_record),
            patch("extractor.surreal_db.get_source_version_state", return_value=None),
            patch.object(eventarc_gcs, "_purge_tombstone_terminal_result", return_value=None),
            patch.object(eventarc_gcs, "_equal_generation_replay_result", return_value=None),
            patch("extractor.llm.llm_gateway.enforce_monthly_budget"),
            patch.object(eventarc_gcs, "_parse_gcs_event_fields") as mock_meta,
        ):
            mock_meta.return_value = {
                "owner_id": "owner-1",
                "source_id": "owner-1:doc",
                "doc_slug": "doc",
                "gcs_generation": 7,
                "title": "t",
                "mime_type": "application/pdf",
                "gcs_uri": "gs://b/raw/x.pdf",
                "sha256": "abc",
            }
            result, error_response = eventarc_gcs._digitalize_or_error_response({}, "b", "raw/x.pdf")

        self.assertIsNone(result)
        self.assertIsNotNone(error_response)
        self.assertEqual(error_response.status_code, 200)
        payload = json.loads(error_response.content)
        self.assertEqual(payload.get("status"), "dropped")
        self.assertEqual(payload.get("reason"), "abnormal-generation-finish")
        self.assertEqual(len(recorded), 1, f"rejection spend never recorded: {recorded}")
        self.assertEqual(recorded[0][0], "gemini-2.5-flash-lite")
        self.assertEqual(recorded[0][1:3], (100, 1500))
        self.assertTrue(recorded[0][3])

    def test_rejection_escapes_missing_object_conversion(self):
        """Round-3 on #577: an AbnormalFinishError raised inside extraction must
        propagate as the rejection vocabulary even when the pinned object has
        simultaneously disappeared — laundering it into ObjectGonePermanentlyError
        would bypass the spend-recording handler and strand billed usage in the
        wrong terminal class."""
        from extractor.llm.llm_transport import AbnormalFinishError

        rejection = self._rejection()
        meta = {
            "owner_id": "owner-1",
            "source_id": "owner-1:doc",
            "doc_slug": "doc",
            "gcs_generation": 7,
            "title": "t",
            "mime_type": "application/pdf",
            "gcs_uri": "gs://b/raw/x.pdf",
            "sha256": "abc",
        }
        from extractor.gcp import gcs as gcs_helpers
        from extractor.llm import llm_stages

        with (
            patch.object(gcs_helpers, "generate_v4_signed_url", return_value="https://signed"),
            patch.object(llm_stages, "extract_anchors_from_gcs_uri", side_effect=rejection),
            patch.object(eventarc_gcs, "_pinned_generation_missing", return_value=True),
            self.assertRaises(AbnormalFinishError) as caught,
        ):
            eventarc_gcs._extract_pinned_generation(meta, gcs_helpers, llm_stages, "b", "raw/x.pdf")

        self.assertIs(caught.exception, rejection, "rejection was laundered into another exception type")
        self.assertFalse(
            isinstance(caught.exception, eventarc_gcs.ObjectGonePermanentlyError),
            "rejection must never convert to the object-gone class",
        )

    def test_deferred_task_swallows_abnormal_finish_terminally(self):
        with (
            patch.object(eventarc_gcs, "_deferred_object_still_exists", return_value=True),
            patch.object(
                eventarc_gcs,
                "_digitalize_gcs_object",
                side_effect=self._rejection(),
            ),
            patch.object(eventarc_gcs, "_enqueue_digitalization_retry") as mock_retry,
        ):
            # Must not raise — a re-raise retries the immutable poison delivery.
            eventarc_gcs.digitalize_gcs_object_task({"event": {"x": 1}, "bucket": "b", "name": "raw/x.pdf"})
        mock_retry.assert_not_called()


class EventarcStatementErrorClassificationTests(TestCase):
    """Round-17 WEBHOOK-F1/F3: a deterministic store-statement failure must be
    terminal at both boundaries — the transport already refuses to retry it,
    so redelivery can only re-bill the extraction to fail the identical write.
    """

    def test_webhook_ack_drops_statement_error_instead_of_503(self):
        from extractor import surreal_db

        payload = {"bucket": "b", "name": "raw/u/x.pdf", "generation": "7"}
        with patch(
            "extractor.gcp.eventarc_gcs._digitalize_gcs_object",
            side_effect=surreal_db.SurrealStatementError("SurrealDB RPC error: schema violation"),
        ):
            result, response = eventarc_gcs._digitalize_or_error_response(payload, "b", "raw/u/x.pdf")
        self.assertIsNone(result)
        self.assertEqual(response.status_code, 200)
        body = json.loads(response.content)
        self.assertEqual(body["status"], "dropped")
        self.assertEqual(body["reason"], "deterministic-store-failure")

    def test_webhook_still_retries_transient_failures(self):
        # Guard against over-correction: a generic failure must keep the
        # retryable 503 contract — only the typed deterministic class drops.
        payload = {"bucket": "b", "name": "raw/u/x.pdf", "generation": "7"}
        with patch(
            "extractor.gcp.eventarc_gcs._digitalize_gcs_object",
            side_effect=ConnectionError("websocket reset"),
        ):
            result, response = eventarc_gcs._digitalize_or_error_response(payload, "b", "raw/u/x.pdf")
        self.assertIsNone(result)
        self.assertEqual(response.status_code, 503)

    def test_deferred_task_ends_chain_on_statement_error_without_rearm(self):
        from extractor import surreal_db

        event = {"bucket": "b", "name": "raw/u/x.pdf", "generation": "7", "_defer_hop": 2}
        task_payload = {"bucket": "b", "name": "raw/u/x.pdf", "event": event}
        with (
            patch("extractor.gcp.eventarc_gcs._deferred_object_still_exists", return_value=True),
            patch(
                "extractor.gcp.eventarc_gcs._digitalize_gcs_object",
                side_effect=surreal_db.SurrealStatementError("SurrealDB RPC error: type coercion failed"),
            ),
            patch("extractor.gcp.eventarc_gcs._mint_insurance_rearm") as rearm,
        ):
            # Must not raise — the chain ends terminally instead of re-arming.
            eventarc_gcs.digitalize_gcs_object_task(task_payload)
        rearm.assert_not_called()
