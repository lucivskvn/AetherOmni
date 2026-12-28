# Copyright (c) 2026 KORDA Contributors.
#
# This file is part of KORDA.

"""Round-13 RAG-3 pin: embedding-reuse lookups must key on raw text.

Chunk rows store unstripped content and the embedding itself is computed on
raw text, so reuse identity is raw-text equality. The pre-fix shape queried
and resolved by stripped text: any chunk with leading/trailing whitespace
could never hit the cache and was re-embedded at provider cost on every
reprocess pass, deterministically."""

from __future__ import annotations

from unittest.mock import MagicMock

from django.test import SimpleTestCase


class EmbeddingReuseKeyTests(SimpleTestCase):
    def test_batch_lookup_receives_raw_texts(self):
        from extractor.rag.rag_embeddings import _lookup_cached_embeddings

        sdb = MagicMock()
        sdb.find_chunk_embeddings_batch.return_value = {}
        chunks = ["  padded chunk  ", "clean chunk"]
        _lookup_cached_embeddings(chunks, sdb)
        queried = sdb.find_chunk_embeddings_batch.call_args.args[0]
        # Raw identity — the stripped form must NOT replace the stored key.
        self.assertIn("  padded chunk  ", queried)
        self.assertNotEqual(queried[0], "padded chunk")

    def test_whitespace_padded_chunk_hits_cache_by_raw_content(self):
        """End-to-end key coherence: a stored row whose content carries
        whitespace (as build_chunk_payload persists it verbatim) must satisfy
        the reuse lookup — the pre-fix stripped-key shape made this
        deterministically unhittable."""
        from extractor.rag.rag_embeddings import _lookup_cached_embeddings

        raw = "  padded chunk  "
        vector = [0.1] * 768
        sdb = MagicMock()
        # The batch map keys on the STORED content, which is raw.
        sdb.find_chunk_embeddings_batch.return_value = {raw: vector}
        final_embeddings, missing_indices, missing_texts = _lookup_cached_embeddings([raw], sdb)
        self.assertEqual(final_embeddings[0], vector)
        self.assertEqual(missing_indices, [])
        self.assertEqual(missing_texts, [])

    def test_whitespace_only_chunk_embeds_nothing(self):
        """The strip survives only as the whitespace gate: whitespace chunks
        never reach the provider regardless of cache state."""
        from extractor.rag.rag_embeddings import _lookup_cached_embeddings

        sdb = MagicMock()
        sdb.find_chunk_embeddings_batch.return_value = {}
        final_embeddings, missing_indices, missing_texts = _lookup_cached_embeddings(["   "], sdb)
        self.assertEqual(final_embeddings, [None])
        self.assertEqual(missing_indices, [])
        self.assertEqual(missing_texts, [])


class TenantScopedReuseTests(SimpleTestCase):
    """Round-15 TENANT-T1 pins: reuse must be tenant-scoped — the pre-fix
    global content match was a cross-tenant content-presence oracle (zero-cost
    embedding passes on probe text prove exact chunks exist in victim corpora
    via tenant-visible cost metrics), a partial embedding-copy channel, and a
    spend offload."""

    def test_batch_lookup_threads_owner_scope(self):
        from extractor.rag.rag_embeddings import _lookup_cached_embeddings

        sdb = MagicMock()
        sdb.find_chunk_embeddings_batch.return_value = {}
        _lookup_cached_embeddings(["x"], sdb, scope_owner_id="tenant-a")
        self.assertEqual(sdb.find_chunk_embeddings_batch.call_args.kwargs.get("scope_owner_id"), "tenant-a")

    def test_generate_threads_reuse_scope_into_lookup(self):
        from extractor.rag import rag_embeddings

        captured = {}
        real_lookup = rag_embeddings._lookup_cached_embeddings

        def spy(chunks_list, surreal_db, *, scope_owner_id=None):
            captured["scope"] = scope_owner_id
            return real_lookup(chunks_list, surreal_db, scope_owner_id=scope_owner_id)

        from unittest.mock import patch

        sdb = MagicMock()
        sdb.find_chunk_embeddings_batch.return_value = {}
        with (
            patch.object(rag_embeddings, "_lookup_cached_embeddings", side_effect=spy),
            patch("extractor.rag.rag_embeddings.is_offline", return_value=True),
        ):
            # Offline terminal leg avoids provider machinery; what matters is
            # the scope arriving at the lookup layer.
            try:
                rag_embeddings.generate_surreal_embeddings(["x"], reuse_scope_owner_id="tenant-b")
            except Exception:
                pass
        self.assertEqual(captured.get("scope"), "tenant-b")

    def test_none_scope_disables_single_lookup(self):
        """An unscoped caller gets NO reuse — recompute is the conservative
        direction and an unscoped caller is a bug in the making."""
        from unittest.mock import patch

        from extractor.surreal import surreal_chunks

        with (
            patch("extractor.surreal.surreal_chunks.is_offline", return_value=False),
            patch("extractor.surreal_db.run") as mock_run,
        ):
            self.assertIsNone(surreal_chunks.find_chunk_embedding("probe text"))
            mock_run.assert_not_called()

    def test_none_scope_disables_batch_lookup(self):
        from unittest.mock import patch

        from extractor.surreal import surreal_chunks

        with (
            patch("extractor.surreal.surreal_chunks.is_offline", return_value=False),
            patch("extractor.surreal_db.run") as mock_run,
        ):
            self.assertEqual(surreal_chunks.find_chunk_embeddings_batch(["probe"]), {})
            mock_run.assert_not_called()

    def test_scoped_batch_sql_carries_tenant_predicate(self):
        """The SQL itself: reuse candidates restricted to same-owner or
        explicit-public documents — never the whole table."""
        from unittest.mock import patch

        from extractor.surreal import surreal_chunks

        captured = {}

        def fake_run(sql, params=None):
            captured["sql"] = sql
            captured["params"] = params or {}
            return []

        with (
            patch("extractor.surreal.surreal_chunks.is_offline", return_value=False),
            patch("extractor.surreal_db.run", side_effect=fake_run),
            patch("extractor.surreal_db.first_result", return_value=[]),
            patch("extractor.surreal.surreal_chunks.current_embedding_model", return_value="m"),
        ):
            surreal_chunks.find_chunk_embeddings_batch(["probe"], scope_owner_id="tenant-a")

        sql = captured["sql"]
        self.assertIn("uploaded_by_id = $scope_owner OR is_public = true", sql)
        self.assertIn("doc_uuid INSIDE $scope_docs", sql)
        self.assertEqual(captured["params"].get("scope_owner"), "tenant-a")

    def test_offline_skips_reuse_by_design(self):
        """Offline embeddings are deterministic zero-cost — reuse is valueless
        there, and keeping the scope SQL production-only shrinks the offline
        emulation surface."""
        from unittest.mock import patch

        from extractor.surreal import surreal_chunks

        with patch("extractor.surreal.surreal_chunks.is_offline", return_value=True):
            self.assertIsNone(surreal_chunks.find_chunk_embedding("x", scope_owner_id="t"))
            self.assertEqual(surreal_chunks.find_chunk_embeddings_batch(["x"], scope_owner_id="t"), {})

    def test_multi_statement_response_extracts_select_rows_not_let_null(self):
        """Regression pin for the extraction bug the LET shape introduces:
        surreal responds per-statement — the LET carries a null payload, the
        SELECT the rows. Extracting the FIRST statement result (the pre-fix
        shape of this lane) would read the LET's null and silently disable
        reuse forever."""
        from unittest.mock import patch

        from extractor.surreal import surreal_chunks

        vector = [0.2] * 768
        wire_response = [
            {"result": None, "status": "OK"},  # LET — null payload
            {"result": [{"content": "probe", "embedding": vector}], "status": "OK"},  # SELECT rows
        ]

        with (
            patch("extractor.surreal.surreal_chunks.is_offline", return_value=False),
            patch("extractor.surreal_db.run", return_value=wire_response),
            patch("extractor.surreal.surreal_chunks.current_embedding_model", return_value="m"),
        ):
            mapping = surreal_chunks.find_chunk_embeddings_batch(["probe"], scope_owner_id="tenant-a")

        self.assertEqual(mapping.get("probe"), vector)
