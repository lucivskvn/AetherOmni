from unittest.mock import MagicMock, patch

from django.test import TestCase

from extractor.models import SourceDocument


class RetrievalScopeStatusBoundaryTests(TestCase):
    """B1/B2 regression pins: the COMPLETED-status retrieval boundary is uniform —
    staff scope and the offline leg must not ground answers in chunks of documents
    the pipeline adjudicated broken."""

    def test_staff_scope_resolves_completed_only_not_unscoped(self):
        """A staff RAG query must not use the None 'unscoped' sentinel — that leg
        scans chunks of every document regardless of status. Staff scope resolves
        through list_document_uuids(user_id=None): no visibility clause, but the
        unconditional COMPLETED predicate."""
        from extractor.rag.core import _get_surreal_uuids

        staff = MagicMock()
        staff.is_authenticated = True
        staff.is_staff = True
        staff.is_superuser = False
        with (
            patch("extractor.rag.core.is_offline", return_value=False),
            patch("extractor.rag.core.is_staff_or_admin", return_value=True),
            patch("extractor.surreal_db.list_document_uuids", return_value=["uuid-1"]) as mock_list,
        ):
            result = _get_surreal_uuids(staff, None, actor_id="sub-1")
        self.assertEqual(result, ["uuid-1"], "staff scope returned the unscoped sentinel or diverged")
        # user_id=None is exactly staff scope: no visibility clause, COMPLETED-only.
        _args, kwargs = mock_list.call_args
        self.assertIsNone(kwargs.get("user_id"), "staff resolution must carry no user visibility clause")
        self.assertFalse(kwargs.get("anonymous", True))

    def test_offline_scope_excludes_non_completed_documents(self):
        """The offline leg applies the same boundary: FAILED/in-flight documents
        must not contribute chunks to any caller's retrieval scope."""
        from django.contrib.auth import get_user_model

        from extractor.rag.core import _get_offline_uuids

        User = get_user_model()
        # Staff visibility (visibility_q None → unscoped within the status
        # boundary) isolates the pin on the status predicate itself.
        user = User.objects.create_user(username="scope-pin-user", is_staff=True)
        completed = SourceDocument.objects.create(
            original_filename="good.pdf",
            file_hash="hash-completed-pin",
            status="COMPLETED",
        )
        failed = SourceDocument.objects.create(
            original_filename="broken.pdf",
            file_hash="hash-failed-pin",
            status="FAILED",
        )
        pending = SourceDocument.objects.create(
            original_filename="inflight.pdf",
            file_hash="hash-pending-pin",
            status="PENDING",
        )
        result = _get_offline_uuids(user, None)
        self.assertIn(str(completed.uuid), result)
        self.assertNotIn(str(failed.uuid), result, "FAILED document inside offline retrieval scope")
        self.assertNotIn(str(pending.uuid), result, "PENDING document inside offline retrieval scope")


class SurrealDBSearchTestCase(TestCase):
    """Verifies that SurrealDB vector search integration ranks and returns sources perfectly."""

    @patch("extractor.rag.core.is_offline", return_value=False)
    @patch("extractor.llm.llm_gateway.execute_embed_content_with_fallback")
    def test_query_embedding_rejects_wrong_width_vector(self, mock_execute, _mock_online):
        # A provider returning a wrong-width vector must fail loud: unguarded,
        # every HNSW query raises and the pipeline degrades to silent permanent
        # BM25-only — the masked-outage shape the strict-librarian embedder
        # already guards against.
        from extractor.llm.llm_gateway import GeminiProcessingError
        from extractor.rag.core import get_query_embedding

        mock_emb_val = MagicMock()
        mock_emb_val.values = [0.1] * 3072  # legacy/parent-model width, not 768
        mock_resp = MagicMock()
        mock_resp.embeddings = [mock_emb_val]
        mock_execute.return_value = mock_resp

        # Precisely GeminiProcessingError: a plain ValueError would be
        # misreported by the synchronous view as HTTP 400 "invalid search
        # parameters" for what is actually a provider failure.
        with self.assertRaises(GeminiProcessingError) as ctx:
            get_query_embedding("test query")
        self.assertIn("3072", str(ctx.exception))

    @patch("extractor.rag.core.generate_llm_content_unified")
    @patch("extractor.llm.llm_gateway.execute_embed_content_with_fallback")
    @patch("extractor.surreal_db.search_chunks_hnsw")
    def test_surreal_hnsw_search(self, mock_search_chunks, mock_execute, mock_generate):
        doc = SourceDocument.objects.create(
            original_filename="test_doc.pdf",
            file_hash="mock-hash-123",
            title="Islamic Knowledge",
            author="Scholar A",
            language="Arabic",
            status="COMPLETED",
        )

        query_emb = [1.0, 0.0] * 384

        mock_search_chunks.return_value = [
            {"doc_uuid": str(doc.uuid), "content": "Content of chunk 1", "chunk_index": 1},
            {"doc_uuid": str(doc.uuid), "content": "Content of chunk 2", "chunk_index": 2},
            {"doc_uuid": str(doc.uuid), "content": "Content of chunk 3", "chunk_index": 3},
        ]

        mock_emb_val = MagicMock()
        mock_emb_val.values = query_emb
        mock_query_resp = MagicMock()
        mock_query_resp.embeddings = [mock_emb_val]
        mock_execute.return_value = mock_query_resp

        mock_unified_resp = MagicMock()
        mock_unified_resp.text = "Mock RAG Answer based on grounded sources."
        mock_generate.return_value = mock_unified_resp

        # Run query with temporary GEMINI_API_KEY setting set
        with self.settings(GEMINI_API_KEY="mock-api-key"):
            from extractor.rag.core import query_semantic_knowledge_rag

            results = query_semantic_knowledge_rag(
                query="test query about islamic knowledge", document_ids=[doc.id], top_k=5
            )

        self.assertIsInstance(results, dict)
        self.assertIn("answer", results)
        self.assertEqual(results["answer"], "Mock RAG Answer based on grounded sources.")
        self.assertIn("sources", results)

        # Verify order of sources: Chunk 1, Chunk 2, Chunk 3
        sources = results["sources"]
        self.assertEqual(len(sources), 3)
        self.assertEqual(sources[0]["chunk_index"], 1)
        self.assertEqual(sources[1]["chunk_index"], 2)
        self.assertEqual(sources[2]["chunk_index"], 3)

    @patch("extractor.surreal_db.search_chunks_bm25")
    @patch("extractor.surreal_db.search_chunks_hnsw")
    def test_dense_leg_failure_degrades_to_bm25_only(self, mock_hnsw, mock_bm25):
        """A dense-leg failure (for instance a query vector the fixed-width
        HNSW index rejects) must not take the sparse leg down with it."""
        from extractor.rag.core import _retrieve_matching_chunks

        mock_hnsw.side_effect = RuntimeError("SurrealDB query failed: dimension mismatch")
        mock_bm25.return_value = [{"doc_uuid": "d1", "chunk_index": 3}]
        out = _retrieve_matching_chunks([0.1] * 768, "q", None, 5)
        self.assertIsNotNone(out)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["chunk_index"], 3)

    @patch("extractor.surreal_db.search_chunks_bm25")
    @patch("extractor.surreal_db.search_chunks_hnsw")
    def test_both_legs_failing_is_a_backend_outage(self, mock_hnsw, mock_bm25):
        """Only when both legs fail does the AUD-349 None-outage contract apply."""
        from extractor.rag.core import _retrieve_matching_chunks

        mock_hnsw.side_effect = RuntimeError("dense down")
        mock_bm25.side_effect = OSError("sparse down")
        self.assertIsNone(_retrieve_matching_chunks([0.1] * 768, "q", None, 5))

    @patch("extractor.surreal_db.search_chunks_bm25")
    @patch("extractor.surreal_db.search_chunks_hnsw")
    def test_sparse_leg_failure_degrades_to_dense_only(self, mock_hnsw, mock_bm25):
        from extractor.rag.core import _retrieve_matching_chunks

        mock_hnsw.return_value = [{"doc_uuid": "d2", "chunk_index": 7}]
        mock_bm25.side_effect = RuntimeError("sparse down")
        out = _retrieve_matching_chunks([0.1] * 768, "q", None, 5)
        self.assertIsNotNone(out)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["chunk_index"], 7)
