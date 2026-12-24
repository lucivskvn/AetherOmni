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
