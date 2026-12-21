"""Direct branch tests for extractor.rag.pipeline.prepare_rag_plan.

The plan sequencer was previously exercised only through the sync/streaming
query entry points; these tests drive each terminal status branch directly.
"""

from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase

from extractor.rag.core import GroundedContext, RagRequestContext
from extractor.rag.pipeline import prepare_rag_plan

_DEFAULT_REQUEST_CONTEXT = RagRequestContext("clean query", "scope:", "cache-key", ["uuid-1"])


def _context(return_value=_DEFAULT_REQUEST_CONTEXT):
    return patch("extractor.rag.core.rag_request_context", return_value=return_value)


class PrepareRagPlanTests(SimpleTestCase):
    def setUp(self):
        patches = {
            "context": _context(),
            "kv": patch("extractor.rag.core.lookup_kv_cache", return_value=None),
            "embedding": patch("extractor.rag.core.get_query_embedding", return_value=[0.1, 0.2]),
            "enqueue": patch("extractor.rag.rag_memory.enqueue_user_preference_memory"),
            "semantic": patch("extractor.rag.core.lookup_semantic_cache", return_value=None),
            "memories": patch("extractor.rag.rag_memory.fetch_user_memories_block", return_value="memories"),
            "retrieve": patch(
                "extractor.rag.core.retrieve_grounded_context",
                return_value=GroundedContext([{"id": "c1"}], "context", [{"title": "doc"}]),
            ),
            "model": patch("extractor.rag.core.get_selected_rag_model", return_value="gemini-test"),
        }
        self.mocks = {name: p.start() for name, p in patches.items()}
        self.addCleanup(lambda: [p.stop() for p in patches.values()])

    def test_kv_cache_hit_short_circuits(self):
        hit = {"answer": "cached"}
        self.mocks["kv"].return_value = hit
        plan = prepare_rag_plan("query", user=SimpleNamespace())
        self.assertEqual(plan.status, "cache_hit")
        self.assertIs(plan.result, hit)
        self.mocks["embedding"].assert_not_called()
        self.mocks["retrieve"].assert_not_called()

    def test_embedding_failure_surfaces_error(self):
        boom = RuntimeError("embed backend down")
        self.mocks["embedding"].side_effect = boom
        plan = prepare_rag_plan("query")
        self.assertEqual(plan.status, "embedding_failed")
        self.assertIs(plan.error, boom)
        self.mocks["retrieve"].assert_not_called()

    def test_semantic_cache_hit_after_kv_miss(self):
        hit = {"answer": "semantic"}
        self.mocks["semantic"].return_value = hit
        plan = prepare_rag_plan("query", document_ids=[1, 2])
        self.assertEqual(plan.status, "cache_hit")
        self.assertIs(plan.result, hit)
        self.mocks["enqueue"].assert_not_called()
        self.mocks["retrieve"].assert_not_called()

    def test_unavailable_when_retrieval_returns_none(self):
        self.mocks["retrieve"].return_value = GroundedContext(None, "", [])
        plan = prepare_rag_plan("query")
        self.assertEqual(plan.status, "unavailable")
        self.assertEqual(plan.context_str, "")

    def test_no_context_when_retrieval_empty(self):
        self.mocks["retrieve"].return_value = GroundedContext([], "", [])
        plan = prepare_rag_plan("query")
        self.assertEqual(plan.status, "no_context")

    def test_ready_plan_populates_all_fields(self):
        user = SimpleNamespace(pk=7)
        plan = prepare_rag_plan("  spaced query  ", document_ids=["d1"], top_k=3, user=user, actor_id="actor")
        self.assertEqual(plan.status, "ready")
        self.assertEqual(plan.query_cleaned, "clean query")
        self.assertEqual(plan.scope_part, "scope:")
        self.assertEqual(plan.cache_key, "cache-key")
        self.assertEqual(plan.allowed_uuids, ["uuid-1"])
        self.assertEqual(plan.query_embedding, [0.1, 0.2])
        self.assertEqual(plan.user_memories_block, "memories")
        self.assertEqual(plan.context_str, "context")
        self.assertEqual(plan.sources, [{"title": "doc"}])
        self.assertEqual(plan.selected_model, "gemini-test")

        # Request context resolves the scope; both cache lookups consume it.
        self.mocks["context"].assert_called_once_with("  spaced query  ", ["d1"], user, "actor")
        self.mocks["kv"].assert_called_once_with("cache-key", allowed_uuids=["uuid-1"])
        self.mocks["semantic"].assert_called_once_with(
            "cache-key",
            query_embedding=[0.1, 0.2],
            user_part="scope:",
            allowed_uuids=["uuid-1"],
        )
        self.mocks["retrieve"].assert_called_once_with([0.1, 0.2], "clean query", ["uuid-1"], 3)
        self.mocks["enqueue"].assert_called_once_with(user, "clean query", "actor")
        self.mocks["memories"].assert_called_once_with(user, [0.1, 0.2], actor_id="actor")

    def test_memory_enqueue_runs_after_semantic_lookup(self):
        """Spend contract: the preference distillation (a paid distill plus a
        paid embed per call) must not fire on cache hits — a hit means the
        query text was already processed or is a semantic near-duplicate the
        distiller's own similarity dedupe absorbs. Cache hits are near-$0."""
        calls = []
        self.mocks["enqueue"].side_effect = lambda *a: calls.append("enqueue")
        self.mocks["semantic"].side_effect = lambda *a, **k: calls.append("semantic") or None
        prepare_rag_plan("query")
        self.assertEqual(calls, ["semantic", "enqueue"])


class StreamShapeTests(SimpleTestCase):
    """stream_query_rag frame shapes must mirror the sync answer semantics."""

    def test_no_context_streams_answer_shape_not_error(self):
        """no_context is an informational outcome: the sync path renders it as a
        normal answer, and an SSE error frame would instead clear partials and
        escalate to a blocking alert for the identical condition."""
        from extractor.rag.core import stream_query_rag

        plan = SimpleNamespace(status="no_context")
        with patch("extractor.rag.pipeline.prepare_rag_plan", return_value=plan):
            frames = list(stream_query_rag("query"))
        import json as _json

        events = [_json.loads(f.removeprefix("data: ").strip()) for f in frames]
        self.assertFalse(any("error" in e for e in events), "no_context must not surface as an SSE error frame")
        self.assertIn("sources", events[0])
        self.assertTrue(any("No relevant source context" in e.get("token", "") for e in events))
        self.assertEqual(events[-1], {"done": True})
