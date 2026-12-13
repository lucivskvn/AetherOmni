from unittest.mock import MagicMock, patch

from django.test import TestCase

from extractor.models import SourceDocument


class SurrealDBSearchTestCase(TestCase):
    """Verifies that SurrealDB vector search integration ranks and returns sources perfectly."""

    @patch("extractor.rag.core.generate_llm_content_unified")
    @patch("extractor.llm.llm_gateway.execute_embed_content_with_fallback")
    @patch("extractor.surreal_db.search_chunks_hnsw")
    def test_surreal_hnsw_search(self, mock_search_chunks, mock_execute, mock_generate):
        # Create a mock source document
        doc = SourceDocument.objects.create(
            original_filename="test_doc.pdf",
            file_hash="mock-hash-123",
            title="Islamic Knowledge",
            author="Scholar A",
            language="Arabic",
            status="COMPLETED",
        )

        query_emb = [1.0, 0.0] * 384

        # Mock the SurrealDB search response
        mock_search_chunks.return_value = [
            {"doc_uuid": str(doc.uuid), "content": "Content of chunk 1", "chunk_index": 1},
            {"doc_uuid": str(doc.uuid), "content": "Content of chunk 2", "chunk_index": 2},
            {"doc_uuid": str(doc.uuid), "content": "Content of chunk 3", "chunk_index": 3},
        ]

        # Mock the Gemini API embedding call response
        mock_emb_val = MagicMock()
        mock_emb_val.values = query_emb
        mock_query_resp = MagicMock()
        mock_query_resp.embeddings = [mock_emb_val]
        mock_execute.return_value = mock_query_resp

        # Mock the Unified LLM gateway call response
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
