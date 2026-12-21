from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.test import TestCase, override_settings

from extractor.models import SourceDocument, SystemSettings
from extractor.rag.core import query_semantic_knowledge_rag
from extractor.rag.rag_memory import is_preference_signal


class MultiModelMemoryCachingTestCase(TestCase):
    """Verifies hybrid memory intent detection, fallback cascades, and SurrealDB RAG response caching."""

    def setUp(self):
        self.settings_obj = SystemSettings.get_or_create_settings()
        self.settings_obj.selected_model = "auto"
        self.settings_obj.save()

    def test_is_preference_signal(self):
        # High intent preference signals
        self.assertTrue(is_preference_signal("remember that I prefer extremely short answers"))
        self.assertTrue(is_preference_signal("always write responses in Arabic"))
        self.assertTrue(is_preference_signal("I prefer classical sources"))

        # Simple Q&As (should be gated / skipped)
        self.assertFalse(is_preference_signal("what is the capital of Saudi Arabia?"))
        self.assertFalse(is_preference_signal("when was this book written?"))
        # "can you" politeness markers are questions, not preferences — storing
        # them as persistent memories would pollute retrieval with plain Q&A.
        self.assertFalse(is_preference_signal("can you explain the difference between mitosis and meiosis?"))
        self.assertFalse(is_preference_signal("can you summarize this document?"))
        # The narrowing is surgical: a directive inside a can-you phrasing is
        # still preference-shaped through its own alternative.
        self.assertTrue(is_preference_signal("can you please use bullet points in your answers?"))
        # Persistent directives survive through the always+verb family even in
        # can-you phrasing — "can you always answer in Arabic?" is a standing
        # preference, not a question.
        self.assertTrue(is_preference_signal("can you always answer in Arabic?"))
        self.assertTrue(is_preference_signal("always respond with citations"))
        # ...while observational uses of "always" stay out of the memory lane.
        self.assertFalse(is_preference_signal("does the sun always rise in the east?"))

    @patch("extractor.llm.llm_transport._call_direct_gemini")
    def test_progressive_deprecation_fallback_chain(self, mock_direct_gemini):
        # Simulate a "Not Found" error for the first model attempt, triggering a fallback cascade
        mock_response = MagicMock()
        mock_response.text = "Grounded answer from stable fallback."
        mock_response.input_tokens = 100
        mock_response.output_tokens = 50
        mock_response.cost_usd = Decimal("0.0001")
        mock_response.model_used = "gemini-3.1-flash-lite"

        # First call throws, second call succeeds
        mock_direct_gemini.side_effect = [
            Exception("API Error: Model 'gemini-9.9-flash' not found. Please use stable alternatives."),
            mock_response,
        ]

        from extractor.llm.llm_gateway import generate_llm_content_unified

        with self.assertLogs("extractor.llm.llm_transport", level="WARNING") as log_capture:
            result = generate_llm_content_unified(prompt="Hello", model_name="gemini-9.9-flash")

        self.assertEqual(result.text, "Grounded answer from stable fallback.")
        self.assertEqual(result.model_used, "gemini-3.1-flash-lite")
        # Assert direct gemini was called twice (initial failed attempt + fallback successful attempt)
        self.assertEqual(mock_direct_gemini.call_count, 2)
        self.assertTrue(
            any(
                "Unknown Gemini model 'gemini-9.9-flash'" in message or "failed or rate-limited" in message
                for message in log_capture.output
            )
        )

    @patch("extractor.llm.llm_transport.call_openrouter")
    @patch("extractor.llm.llm_transport._call_direct_gemini")
    @patch("os.getenv")
    def test_cross_provider_429_failover(self, mock_getenv, mock_direct_gemini, mock_openrouter):
        # Configure OPENROUTER_API_KEY through the env mock
        mock_getenv.side_effect = lambda key, default=None: (
            "mock-openrouter-key" if key == "OPENROUTER_API_KEY" else default
        )

        # Simulate a "429 Resource Exhausted" rate-limit error for all direct Gemini attempts
        mock_direct_gemini.side_effect = Exception("API Error: 429 Resource Exhausted. Daily quota exceeded.")

        # Mock a successful OpenRouter reply from Free Router
        mock_response = MagicMock()
        mock_response.text = "Answer from OpenRouter free-tier backup."
        mock_response.model_used = "openrouter/free"
        mock_openrouter.return_value = mock_response

        from extractor.llm.llm_gateway import generate_llm_content_unified

        with self.assertLogs("extractor.llm.llm_transport", level="WARNING"):
            result = generate_llm_content_unified(prompt="Hello", model_name="gemini-3.1-flash-lite")

        # Ensure it fell back successfully to OpenRouter free router
        self.assertEqual(result.text, "Answer from OpenRouter free-tier backup.")
        self.assertEqual(result.model_used, "openrouter/free")
        # Direct Gemini should have been tried for fallback candidates
        self.assertTrue(mock_direct_gemini.call_count > 1)
        mock_openrouter.assert_called_once_with("Hello", system_instruction=None, model_name="openrouter/free")

    @patch("extractor.rag.core.generate_llm_content_unified")
    @patch("extractor.llm.llm_gateway.execute_embed_content_with_fallback")
    @patch("extractor.surreal_db.kv_cache_get")
    @patch("extractor.surreal_db.kv_cache_set")
    @patch("extractor.surreal_db.search_rag_cache_hnsw")
    @patch("extractor.surreal_db.search_chunks_hnsw")
    def test_surreal_rag_response_caching(
        self, mock_search_chunks, mock_search_rag, mock_kv_set, mock_kv_get, mock_execute, mock_unified
    ):
        doc = SourceDocument.objects.create(
            original_filename="sample_rag.txt", file_hash="mock-rag-hash", title="Islamic History", status="COMPLETED"
        )

        mock_emb_val = MagicMock()
        mock_emb_val.values = [0.1] * 768
        mock_query_resp = MagicMock()
        mock_query_resp.embeddings = [mock_emb_val]
        mock_execute.return_value = mock_query_resp

        mock_search_chunks.return_value = [
            {
                "id": "chunks:123",
                "doc_uuid": str(doc.uuid),
                "content": "Caliphate history content",
                "language": "English",
                "chunk_index": 0,
            }
        ]

        mock_unified_resp = MagicMock()
        mock_unified_resp.text = "Calculated history answer."
        mock_unified.return_value = mock_unified_resp

        # Mock cache miss for first search, cache hit for second
        mock_kv_get.side_effect = [None, {"answer": "Calculated history answer.", "sources": []}]
        mock_search_rag.return_value = []

        # First search: executes model
        with self.settings(GEMINI_API_KEY="mock-api-key"):
            res1 = query_semantic_knowledge_rag("history query", top_k=1)

        self.assertEqual(res1["answer"], "Calculated history answer.")
        self.assertEqual(mock_unified.call_count, 1)

        # Second search: hits KV cache
        with self.settings(GEMINI_API_KEY="mock-api-key"):
            res2 = query_semantic_knowledge_rag("history query", top_k=1)

        self.assertEqual(res2["answer"], "Calculated history answer.")
        self.assertEqual(mock_unified.call_count, 1)


class ActorIdentityFallbackTestCase(TestCase):
    """AUD-377: production sessions key memories by the Supabase actor id
    only — the local Django PK is an offline-only compatibility fallback."""

    def _user(self):
        return MagicMock(is_authenticated=True, id=5)

    @override_settings(SURREALDB_OFFLINE=False)
    @patch("extractor.surreal_db.search_user_memories", return_value=[])
    @patch("extractor.surreal_db.count_user_memories", return_value=0)
    def test_fetch_memories_empty_actor_fails_closed_in_production(self, _count, search):
        from extractor.rag.rag_memory import fetch_user_memories_block

        self.assertEqual(fetch_user_memories_block(self._user(), [0.1], actor_id=""), "")
        search.assert_not_called()

    @override_settings(SURREALDB_OFFLINE=False)
    @patch("extractor.surreal_db.search_user_memories", return_value=[])
    @patch("extractor.surreal_db.count_user_memories", return_value=1)
    def test_fetch_memories_actor_id_used_verbatim(self, _count, search):
        from extractor.rag.rag_memory import fetch_user_memories_block

        fetch_user_memories_block(self._user(), [0.1], actor_id="supabase-uuid-1")
        search.assert_called_once()
        self.assertEqual(search.call_args.args[0], "supabase-uuid-1")

    @override_settings(SURREALDB_OFFLINE=True)
    @patch("extractor.surreal_db.search_user_memories", return_value=[])
    @patch("extractor.surreal_db.count_user_memories", return_value=1)
    def test_fetch_memories_empty_actor_uses_pk_offline(self, _count, search):
        from extractor.rag.rag_memory import fetch_user_memories_block

        fetch_user_memories_block(self._user(), [0.1], actor_id="")
        search.assert_called_once()
        self.assertEqual(search.call_args.args[0], "5")

    @override_settings(SURREALDB_OFFLINE=False)
    @patch("extractor.tasks.cloud_tasks.enqueue")
    def test_enqueue_memory_empty_actor_skips_production(self, mock_enqueue):
        from extractor.rag.rag_memory import enqueue_user_preference_memory

        enqueue_user_preference_memory(self._user(), "I prefer concise answers", "")
        mock_enqueue.assert_not_called()

    @override_settings(SURREALDB_OFFLINE=False)
    @patch("extractor.tasks.cloud_tasks.enqueue")
    def test_enqueue_memory_actor_id_used_verbatim(self, mock_enqueue):
        from extractor.rag.rag_memory import enqueue_user_preference_memory

        enqueue_user_preference_memory(self._user(), "I prefer concise answers", "supabase-uuid-1")
        mock_enqueue.assert_called_once()
        self.assertEqual(mock_enqueue.call_args.args[1]["user_id"], "supabase-uuid-1")

    @override_settings(SURREALDB_OFFLINE=True)
    @patch("extractor.tasks.cloud_tasks.enqueue")
    def test_enqueue_memory_uses_pk_offline(self, mock_enqueue):
        from extractor.rag.rag_memory import enqueue_user_preference_memory

        enqueue_user_preference_memory(self._user(), "I prefer concise answers", None)
        mock_enqueue.assert_called_once()
        self.assertEqual(mock_enqueue.call_args.args[1]["user_id"], "5")
