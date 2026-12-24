from unittest.mock import MagicMock, patch

from django.test import TestCase

from extractor.rag.rag_chunks import ensure_document_chunks_loaded


class RagPerformanceTestCase(TestCase):
    @patch("extractor.surreal_db.run")
    def test_ensure_chunks_loaded_single_uuid(self, mock_run):
        # 1. Single UUID (string) should query database once
        mock_run.return_value = [
            {"status": "OK", "result": [{"n": 5, "doc_uuid": "11111111-1111-1111-1111-111111111111"}]}
        ]
        doc_uuid = "11111111-1111-1111-1111-111111111111"

        ensure_document_chunks_loaded(doc_uuid)
        self.assertEqual(mock_run.call_count, 1)

    @patch("extractor.surreal_db.run")
    def test_ensure_chunks_loaded_optimized_bulk(self, mock_run):
        # 2. Multiple UUIDs should query database exactly once (solving N+1!)
        mock_run.return_value = [
            {
                "status": "OK",
                "result": [
                    {"n": 5, "doc_uuid": "11111111-1111-1111-1111-111111111111"},
                    {"n": 2, "doc_uuid": "22222222-2222-2222-2222-222222222222"},
                    {"n": 10, "doc_uuid": "33333333-3333-3333-3333-333333333333"},
                ],
            }
        ]

        doc_uuids = [
            "11111111-1111-1111-1111-111111111111",
            "22222222-2222-2222-2222-222222222222",
            "33333333-3333-3333-3333-333333333333",
        ]

        ensure_document_chunks_loaded(doc_uuids)

        # Verify that only a SINGLE database call was made
        self.assertEqual(mock_run.call_count, 1)

        # Verify the query has $doc_uuids passed
        args, kwargs = mock_run.call_args
        params = args[1] if len(args) > 1 else kwargs.get("params", {})
        self.assertIn("doc_uuids", params)
        self.assertEqual(params["doc_uuids"], doc_uuids)

    @patch("extractor.surreal_db.get_document")
    @patch("extractor.surreal_db.count_documents_chunks", side_effect=RuntimeError("count query failed"))
    def test_ensure_chunks_loaded_skips_regen_when_count_fails(self, _mock_count, mock_get_doc):
        # A failed chunk-count read must not be treated as "all docs missing":
        # that would enqueue a re-embed task per document in scope.
        ensure_document_chunks_loaded(["11111111-1111-1111-1111-111111111111"])
        mock_get_doc.assert_not_called()

    def test_sync_postgres_memories_to_surreal_queries(self):
        from unittest.mock import MagicMock

        from django.contrib.auth import get_user_model

        from extractor.models import UserMemory
        from extractor.rag.rag_memory import _sync_postgres_memories_to_surreal

        User = get_user_model()
        user = User.objects.create_user(username="testsyncuser", password="password")
        UserMemory.objects.create(user=user, memory_text="mem1", embedding=[0.1] * 768)
        UserMemory.objects.create(user=user, memory_text="mem2", embedding=[0.2] * 768)

        mock_surreal_db = MagicMock()

        with self.assertNumQueries(1):
            _sync_postgres_memories_to_surreal(user, mock_surreal_db, UserMemory)

        self.assertEqual(mock_surreal_db.add_user_memory.call_count, 2)


class RegenerateChunksDecisionTreeTestCase(TestCase):
    """Branch coverage for the re-embed regeneration guard.

    The CAS mark-before-enqueue and rollback-on-enqueue-failure are the
    AUD-348/AUD-contract reliability semantics: a COMPLETED doc must never
    carry a stale pending_operation marker, and a failed dispatch must not
    strand the document in a skipped-forever state.
    """

    DOC_UUID = "11111111-1111-1111-1111-111111111111"

    def _doc(self, **overrides):
        doc = {"status": "COMPLETED", "refined_markdown": "# content", "pending_operation": ""}
        doc.update(overrides)
        return doc

    def _sdb(self, cas_result=None):
        sdb = MagicMock()
        sdb.kv_cache_get.return_value = None
        sdb.update_document_cas.return_value = {"id": self.DOC_UUID} if cas_result is None else cas_result
        return sdb

    @patch("extractor.tasks.cloud_tasks.enqueue")
    def test_skips_non_completed_status(self, mock_enqueue):
        from extractor.rag.rag_chunks import _regenerate_chunks_for_doc

        sdb = self._sdb()
        _regenerate_chunks_for_doc(self._doc(status="PROCESSING"), self.DOC_UUID, sdb)
        sdb.kv_cache_get.assert_not_called()
        sdb.update_document_cas.assert_not_called()
        mock_enqueue.assert_not_called()

    @patch("extractor.tasks.cloud_tasks.enqueue")
    def test_skips_empty_refined_markdown(self, mock_enqueue):
        from extractor.rag.rag_chunks import _regenerate_chunks_for_doc

        sdb = self._sdb()
        _regenerate_chunks_for_doc(self._doc(refined_markdown="   "), self.DOC_UUID, sdb)
        sdb.update_document_cas.assert_not_called()
        mock_enqueue.assert_not_called()

    @patch("extractor.tasks.cloud_tasks.enqueue")
    def test_skips_when_reembed_already_pending(self, mock_enqueue):
        from extractor.rag.rag_chunks import _regenerate_chunks_for_doc

        sdb = self._sdb()
        _regenerate_chunks_for_doc(self._doc(pending_operation="reembed"), self.DOC_UUID, sdb)
        sdb.kv_cache_get.assert_not_called()
        sdb.update_document_cas.assert_not_called()
        mock_enqueue.assert_not_called()

    @patch("extractor.tasks.cloud_tasks.enqueue")
    def test_skips_when_regen_marker_present(self, mock_enqueue):
        from extractor.rag.rag_chunks import _regenerate_chunks_for_doc

        sdb = self._sdb()
        sdb.kv_cache_get.return_value = True
        _regenerate_chunks_for_doc(self._doc(), self.DOC_UUID, sdb)
        sdb.update_document_cas.assert_not_called()
        mock_enqueue.assert_not_called()

    @patch("extractor.tasks.cloud_tasks.enqueue")
    def test_continues_when_marker_lookup_fails(self, mock_enqueue):
        from extractor.rag.rag_chunks import _regenerate_chunks_for_doc

        sdb = self._sdb()
        sdb.kv_cache_get.side_effect = RuntimeError("kv down")
        _regenerate_chunks_for_doc(self._doc(), self.DOC_UUID, sdb)
        mock_enqueue.assert_called_once()

    @patch("extractor.tasks.cloud_tasks.enqueue")
    def test_cas_mark_failure_skips_enqueue(self, mock_enqueue):
        from extractor.rag.rag_chunks import _regenerate_chunks_for_doc

        sdb = self._sdb(cas_result=None)
        sdb.update_document_cas.return_value = None
        _regenerate_chunks_for_doc(self._doc(), self.DOC_UUID, sdb)
        mock_enqueue.assert_not_called()
        sdb.kv_cache_set.assert_not_called()
        # The pre-side-effect claim must be released or the marker blocks
        # regeneration for the full 900s TTL.
        sdb.kv_cache_delete.assert_called_once()

    @patch("extractor.tasks.cloud_tasks.enqueue")
    def test_success_marks_enqueues_then_sets_marker(self, mock_enqueue):
        from extractor.models import DocumentStatus
        from extractor.rag.rag_chunks import _regen_marker_key, _regenerate_chunks_for_doc
        from extractor.task_state import PENDING_OPERATION, REEMBED_DOCUMENT_TASK

        sdb = self._sdb()
        _regenerate_chunks_for_doc(self._doc(), self.DOC_UUID, sdb)

        cas_call = sdb.update_document_cas.call_args
        assert cas_call.args[0] == self.DOC_UUID
        assert cas_call.kwargs["allowed_statuses"] == [DocumentStatus.COMPLETED]
        # P2-3: the minted dispatch identity rotates inside the same mutation
        # as the reembed marker — the row carries it before dispatch, so the
        # fenced persist cannot mistake this re-dispatch for a superseded one
        # (a COMPLETED doc still wears its original run's identity).
        marker_payload = cas_call.args[1]
        assert marker_payload[PENDING_OPERATION] == "reembed"
        rotated_identity = marker_payload["cloud_task_name"]
        assert rotated_identity
        enqueue_call = mock_enqueue.call_args
        assert enqueue_call.args[0] == REEMBED_DOCUMENT_TASK
        assert enqueue_call.args[1] == {"document_uuid": self.DOC_UUID}
        # The dispatched delivery must carry the same identity the CAS wrote —
        # a mismatch reopens the claim window the rotation exists to close.
        assert enqueue_call.kwargs["preassigned_task_name"] == rotated_identity
        # Claim-first design: the atomic kv_cache_add IS the marker — no
        # redundant post-enqueue kv_cache_set (the pre-fix double-write let
        # concurrent queries both pass the get-check and double-enqueue).
        sdb.kv_cache_add.assert_called_once()
        claim_args = sdb.kv_cache_add.call_args
        assert claim_args.args[0] == _regen_marker_key(self.DOC_UUID)
        # Round-13 S-F1: the claim value must be a per-attempt unique token,
        # never a constant — kv_cache_add resolves ambiguous-commit collisions
        # by value equality, so constant-valued claims let concurrent queries
        # both conclude they own the marker and duplicate the embedding spend.
        claim_value = claim_args.args[1]
        assert isinstance(claim_value, str), claim_value
        assert len(claim_value) >= 16, claim_value
        assert claim_args.kwargs == {"ttl_seconds": 900}
        sdb.kv_cache_set.assert_not_called()
        sdb.kv_cache_delete.assert_not_called()

    @patch("extractor.tasks.cloud_tasks.enqueue", side_effect=RuntimeError("queue down"))
    def test_enqueue_failure_rolls_back_pending_marker(self, _mock_enqueue):
        from extractor.models import DocumentStatus
        from extractor.rag.rag_chunks import _regenerate_chunks_for_doc
        from extractor.task_state import PENDING_OPERATION

        sdb = self._sdb()
        # Must not raise: the outer guard logs and degrades gracefully.
        _regenerate_chunks_for_doc(self._doc(), self.DOC_UUID, sdb)

        self.assertEqual(sdb.update_document_cas.call_count, 2)
        rollback = sdb.update_document_cas.call_args_list[1]
        # The rollback clears marker and identity together, fenced on the
        # identity this flow wrote — a concurrent rotation that already
        # overwrote it owns the document and must not be clobbered.
        self.assertEqual(rollback.args[1], {PENDING_OPERATION: "", "cloud_task_name": ""})
        self.assertEqual(rollback.kwargs["allowed_statuses"], [DocumentStatus.COMPLETED])
        forward_payload = sdb.update_document_cas.call_args_list[0].args[1]
        self.assertEqual(rollback.kwargs["allowed_cloud_task_names"], [forward_payload["cloud_task_name"]])
        sdb.kv_cache_set.assert_not_called()
        sdb.kv_cache_delete.assert_called_once()
