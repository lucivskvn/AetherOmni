"""Direct tests for extractor.views.view_document_bulk bulk/purge endpoints."""

import uuid
from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import User
from django.contrib.messages import get_messages
from django.test import TestCase, override_settings
from django.urls import reverse

from extractor.models import AuditAction, AuditLog, MonthlySpendLog, SourceDocument, UserMemory


class DocumentBulkViewTestCase(TestCase):
    """Verifies the superuser document purge-all flow and its store cleanup."""

    def setUp(self):
        self.user = User.objects.create_superuser(
            username="bulkadmin", email="bulkadmin@example.com", password="password123"
        )
        self.client.force_login(self.user)

    @override_settings(SURREALDB_OFFLINE=True)
    def test_document_purge_all_view_post(self):
        SourceDocument.objects.create(
            original_filename="doomed.txt", file_hash="hash-doomed", title="Doomed", status="COMPLETED"
        )
        UserMemory.objects.create(user=self.user, memory_text="test memory", embedding=[0.1] * 768)
        MonthlySpendLog.objects.create(year=2026, month=9, accumulated_cost_usd=Decimal("5.00"))
        response = self.client.post(reverse("purge_all_documents"), {"confirm": "RESET"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(SourceDocument.objects.count(), 0)
        self.assertEqual(UserMemory.objects.count(), 0)
        self.assertEqual(MonthlySpendLog.objects.count(), 0)


class BulkDocumentActionTestCase(TestCase):
    """Verifies bulk reprocess/restart and bulk deletion actions."""

    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        self.password = uuid.uuid4().hex
        self.user_email = "scholar.test@example.com"
        self.username = "scholar.test"
        self.user = User.objects.create_user(username=self.username, email=self.user_email, password=self.password)

        self.doc1 = SourceDocument.objects.create(
            original_filename="doc1.pdf",
            file_hash="hash1",
            title="Doc 1",
            status="COMPLETED",
            uploaded_by=self.user,
        )
        self.doc2 = SourceDocument.objects.create(
            original_filename="doc2.pdf",
            file_hash="hash2",
            title="Doc 2",
            status="FAILED",
            uploaded_by=self.user,
        )

    def test_bulk_action_invalid_action(self):
        self.client.force_login(self.user)
        response = self.client.post(
            reverse("bulk_action"),
            {
                "action": "unknown_action",
                "selected_documents": [str(self.doc1.uuid)],
            },
        )
        self.assertEqual(response.status_code, 302)
        messages_list = list(get_messages(response.wsgi_request))
        self.assertTrue(any("Invalid bulk action requested." in str(m) for m in messages_list))

    @patch("extractor.tasks.cloud_tasks.enqueue")
    def test_bulk_restart(self, mock_enqueue):
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("bulk_action"),
            {
                "action": "restart",
                "selected_documents": [str(self.doc1.uuid), str(self.doc2.uuid)],
            },
        )
        self.assertEqual(response.status_code, 302)

        self.doc1.refresh_from_db()
        self.doc2.refresh_from_db()

        # Verify status reset to PENDING and metrics reset to zero
        self.assertEqual(self.doc1.status, "PENDING")
        self.assertEqual(self.doc2.status, "PENDING")
        self.assertEqual(self.doc1.retry_count, 0)
        self.assertEqual(self.doc2.retry_count, 1)
        self.assertEqual(float(self.doc1.cost_usd), 0.0)
        self.assertEqual(self.doc1.input_tokens, 0)
        self.assertEqual(self.doc1.output_tokens, 0)

        # Verify audit logs created
        self.assertTrue(AuditLog.objects.filter(action=AuditAction.DOCUMENT_REQUEUED, user=self.user).exists())

    @patch("extractor.tasks.cloud_tasks.enqueue")
    def test_bulk_restart_counts_non_owned_docs_as_failures(self, mock_enqueue):
        """AUD-H3 regression pin: bulk restart of a document owned by another
        user must surface in the failure tally — the authorization rejection
        was previously a silent no-op with zero feedback."""
        other_user = User.objects.create_user(username="other_bulk_owner", password="Password123!")
        foreign_doc = SourceDocument.objects.create(
            original_filename="foreign.pdf",
            file_hash="hash-foreign",
            title="Foreign Doc",
            status="COMPLETED",
            uploaded_by=other_user,
        )
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("bulk_action"),
            {
                "action": "restart",
                "selected_documents": [str(self.doc1.uuid), str(foreign_doc.uuid)],
            },
        )
        self.assertEqual(response.status_code, 302)

        feedback = " ".join(str(message) for message in get_messages(response.wsgi_request))
        self.assertIn("Successfully queued 1 tasks for reprocessing.", feedback)
        self.assertIn("1 documents could not be re-enqueued.", feedback)

        # The owned document restarted; the foreign document is untouched.
        self.doc1.refresh_from_db()
        self.assertEqual(self.doc1.status, "PENDING")
        foreign_doc.refresh_from_db()
        self.assertEqual(foreign_doc.status, "COMPLETED")

    @override_settings(SURREALDB_OFFLINE=False)
    def test_bulk_restart_surreal_mode_counts_authz_rejections(self):
        """Surreal-mode twin of the offline pin: non-owned documents are NOT
        scope-filtered at fetch time in production — the rejection happens
        inside _restart_single_document — so the failure tally must come from
        the per-doc False return rather than the missing-count alone."""
        from types import SimpleNamespace

        from extractor.views.view_document_bulk import _handle_bulk_restart

        user = User.objects.create_user(username="surreal_mode_viewer", password="Password123!")
        request = MagicMock()
        request.user = user
        request.session = {"supabase_user_id": "viewer-subject-1"}

        owned_uuid = "11111111-1111-1111-1111-111111111111"
        foreign_uuid = "22222222-2222-2222-2222-222222222222"
        missing_uuid = "33333333-3333-3333-3333-333333333333"
        fetched = [
            {
                "doc_uuid": owned_uuid,
                "uploaded_by_id": "viewer-subject-1",
                "status": "COMPLETED",
                "retry_count": 0,
                "title": "Owned",
            },
            {
                "doc_uuid": foreign_uuid,
                "uploaded_by_id": "other-subject-9",
                "status": "COMPLETED",
                "retry_count": 0,
                "title": "Foreign",
            },
        ]
        with (
            patch("extractor.views.view_document_bulk.surreal_db.get_documents", return_value=fetched),
            patch(
                "extractor.views.view_document_bulk.requeue_document_for_reprocessing",
                return_value=SimpleNamespace(reembed_only=False),
            ) as mock_requeue,
            patch("extractor.tasks.cloud_tasks.enqueue_document_task"),
            patch("extractor.views.view_document_bulk.broadcast_status_change"),
            patch("extractor.views.view_common.invalidate_doc_rag_caches"),
            patch("extractor.views.view_common.record_view_audit"),
            patch("extractor.views.view_document_bulk.messages") as mock_messages,
        ):
            _handle_bulk_restart(request, [owned_uuid, foreign_uuid, missing_uuid])

        # The owned document restarted exactly once.
        self.assertEqual(mock_requeue.call_count, 1)
        self.assertEqual(mock_requeue.call_args.args[0], owned_uuid)
        mock_messages.success.assert_called_once_with(request, "Successfully queued 1 tasks for reprocessing.")
        # Failures tally both mechanisms exactly once each: the non-owned
        # document rejected per-doc, and the requested id no row resolved for.
        mock_messages.warning.assert_called_once_with(request, "2 documents could not be re-enqueued.")

    @patch("extractor.tasks.cloud_tasks.enqueue")
    def test_bulk_restart_in_flight_doc_reports_failure_not_silence(self, mock_enqueue):
        """A selected document the pipeline is already processing cannot
        re-enqueue; the feedback message must reflect the no-op rather than
        reporting nothing at all."""
        self.doc1.status = "EXTRACTING"
        self.doc1.save()
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("bulk_action"),
            {
                "action": "restart",
                "selected_documents": [str(self.doc1.uuid)],
            },
        )
        self.assertEqual(response.status_code, 302)

        feedback = " ".join(str(message) for message in get_messages(response.wsgi_request))
        self.assertIn("1 documents could not be re-enqueued.", feedback)
        self.assertNotIn("Successfully queued", feedback)

    @patch("extractor.tasks.cloud_tasks.enqueue")
    def test_bulk_restart_skips_still_queued_pending_doc(self, mock_enqueue):
        """R11-T5: a PENDING document is live queued work — parity with the
        single-retry gate's 409 means bulk restart must skip it rather than
        mint a doomed duplicate delivery and zero its retry counter."""
        self.doc1.status = "PENDING"
        self.doc1.save()
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("bulk_action"),
            {
                "action": "restart",
                "selected_documents": [str(self.doc1.uuid)],
            },
        )
        self.assertEqual(response.status_code, 302)

        feedback = " ".join(str(message) for message in get_messages(response.wsgi_request))
        self.assertIn("1 documents could not be re-enqueued.", feedback)
        self.assertNotIn("Successfully queued", feedback)

    @patch("django.core.files.storage.default_storage.exists", return_value=False)
    @patch("django.core.files.storage.default_storage.delete")
    @patch("extractor.surreal_db.delete_chunks")
    def test_bulk_delete_counts_non_owned_docs_as_failures(
        self, mock_delete_chunks, mock_storage_delete, mock_storage_exists
    ):
        """Bulk delete alignment: the per-doc ownership re-check silently
        dropped non-owned selections from the batch — they must surface in
        the failure tally exactly like bulk restart."""
        other_user = User.objects.create_user(username="other_del_owner", password="Password123!")
        foreign_doc = SourceDocument.objects.create(
            original_filename="foreign_delete.pdf",
            file_hash="hash-foreign-delete",
            title="Foreign Delete Doc",
            status="COMPLETED",
            uploaded_by=other_user,
        )
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("bulk_action"),
            {
                "action": "delete",
                "selected_documents": [self.doc1.id, foreign_doc.id],
            },
        )
        self.assertEqual(response.status_code, 302)

        feedback = " ".join(str(message) for message in get_messages(response.wsgi_request))
        self.assertIn("Deleted 1 documents; 1 could not be removed.", feedback)
        self.assertFalse(SourceDocument.objects.filter(id=self.doc1.id).exists())
        self.assertTrue(SourceDocument.objects.filter(id=foreign_doc.id).exists())

    @patch("django.core.files.storage.default_storage.exists", return_value=False)
    @patch("django.core.files.storage.default_storage.delete")
    @patch("extractor.surreal_db.delete_chunks")
    def test_bulk_delete(self, mock_delete_chunks, mock_storage_delete, mock_storage_exists):
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("bulk_action"),
            {
                "action": "delete",
                "selected_documents": [self.doc1.id, self.doc2.id],
            },
        )
        self.assertEqual(response.status_code, 302)

        # Verify they are deleted from DB
        self.assertEqual(SourceDocument.objects.filter(id__in=[self.doc1.id, self.doc2.id]).count(), 0)

    @patch(
        "extractor.views.view_document_bulk._delete_single_document",
        side_effect=[RuntimeError("storage unavailable"), None],
    )
    def test_bulk_delete_continues_after_individual_failure(self, mock_delete):
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("bulk_action"),
            {
                "action": "delete",
                "selected_documents": [self.doc1.id, self.doc2.id],
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(mock_delete.call_count, 2)
        self.assertIn(
            "1 could not be removed", " ".join(str(message) for message in get_messages(response.wsgi_request))
        )

    @patch("django.core.files.storage.default_storage.exists", return_value=False)
    @patch("django.core.files.storage.default_storage.delete")
    @patch("extractor.surreal_db.delete_chunks")
    def test_bulk_delete_query_efficiency_and_deduplication(
        self, mock_delete_chunks, mock_storage_delete, mock_storage_exists
    ):
        self.client.force_login(self.user)

        # Create 10 documents sharing one storage path (dedup clones)
        docs = []
        for i in range(10):
            docs.append(
                SourceDocument.objects.create(
                    original_filename=f"doc_same_{i}.pdf",
                    file_hash="shared_hash_123",
                    file="uploads/shared_dedup.pdf",
                    title=f"Doc Same {i}",
                    status="COMPLETED",
                    uploaded_by=self.user,
                )
            )

        doc_ids = [d.id for d in docs]

        # +3 vs the no-file baseline: one grouped path COUNT before the batch,
        # one post-batch recount after all rows are gone, and one
        # SystemSettings read for the per-instance CSRF origin cache (the old
        # class-level cache leaked across tests and hid this query).
        with self.assertNumQueries(39):
            response = self.client.post(
                reverse("bulk_action"),
                {
                    "action": "delete",
                    "selected_documents": doc_ids,
                },
            )
            self.assertEqual(response.status_code, 302)

        # Verify they are all deleted from DB
        self.assertEqual(SourceDocument.objects.filter(id__in=doc_ids).count(), 0)

    @patch("django.core.files.storage.default_storage.exists", return_value=True)
    @patch("django.core.files.storage.default_storage.delete")
    @patch("extractor.surreal_db.delete_chunks")
    def test_bulk_delete_sweeps_orphaned_shared_hash(
        self, mock_delete_chunks, mock_storage_delete, mock_storage_exists
    ):
        """Deleting every document sharing a hash must still remove the blob:
        per-row counts skip the physical delete, so the post-batch recount
        sweeps it once the last referrer is gone."""
        self.client.force_login(self.user)
        docs = [
            SourceDocument.objects.create(
                original_filename=f"shared_{i}.pdf",
                file_hash="shared_orphan_hash",
                file="uploads/shared_orphan.pdf",
                title=f"Shared {i}",
                status="COMPLETED",
                uploaded_by=self.user,
            )
            for i in range(3)
        ]

        response = self.client.post(
            reverse("bulk_action"),
            {"action": "delete", "selected_documents": [d.id for d in docs]},
        )

        self.assertEqual(response.status_code, 302)
        mock_storage_delete.assert_called_with("uploads/shared_orphan.pdf")

    @patch("django.core.files.storage.default_storage.exists", return_value=True)
    @patch("django.core.files.storage.default_storage.delete")
    @patch("extractor.surreal_db.delete_chunks")
    def test_bulk_delete_keeps_blob_while_hash_referenced(
        self, mock_delete_chunks, mock_storage_delete, mock_storage_exists
    ):
        """A same-hash document outside the selection keeps the blob alive, so
        the post-batch recount must not delete it."""
        self.client.force_login(self.user)
        selected = SourceDocument.objects.create(
            original_filename="selected.pdf",
            file_hash="kept_hash",
            file="uploads/kept.pdf",
            title="Selected",
            status="COMPLETED",
            uploaded_by=self.user,
        )
        SourceDocument.objects.create(
            original_filename="keeper.pdf",
            file_hash="kept_hash",
            file="uploads/kept.pdf",
            title="Keeper",
            status="COMPLETED",
            uploaded_by=self.user,
        )

        response = self.client.post(
            reverse("bulk_action"),
            {"action": "delete", "selected_documents": [selected.id]},
        )

        self.assertEqual(response.status_code, 302)
        mock_storage_delete.assert_not_called()


class UnresolvedSelectionCountTests(TestCase):
    """CodeRabbit PRRT_kwDOTRHqtc7H1GdI: equivalent forms of the same row —
    ``UUID`` and ``documents:UUID``, or offline int id plus uuid — must not
    count as an unresolved failure when the selection fully resolves."""

    def test_duplicate_identity_forms_count_zero_unresolved(self):
        from extractor.views.view_document_bulk import _count_unresolved_selections

        uid = "11111111-1111-4111-8111-111111111111"
        docs = [{"doc_uuid": uid, "id": f"documents:{uid}"}]
        # Both raw forms resolve to the same document — nothing is unresolved.
        self.assertEqual(_count_unresolved_selections([uid, f"documents:{uid}"], docs), 0)

    def test_genuinely_missing_selection_counts_once_per_distinct_identity(self):
        from extractor.views.view_document_bulk import _count_unresolved_selections

        uid = "11111111-1111-4111-8111-111111111111"
        missing = "22222222-2222-4222-8222-222222222222"
        docs = [{"doc_uuid": uid}]
        # The missing id in both forms is ONE unresolved document, not two.
        self.assertEqual(_count_unresolved_selections([uid, missing, f"documents:{missing}"], docs), 1)

    def test_undashed_hex_and_leading_zero_spellings_canonicalize(self):
        """CodeRabbit PRRT_kwDOTRHqtc7H57EH: alternate spellings of the same
        identity must not phantom-fail — UUID() accepts undashed hex and the
        lookup canonicalizes both sides identically."""
        from extractor.views.view_document_bulk import _count_unresolved_selections

        dashed = "11111111-1111-4111-8111-111111111111"
        undashed = dashed.replace("-", "").upper()
        docs = [{"doc_uuid": dashed, "id": 5}]
        self.assertEqual(_count_unresolved_selections([undashed], docs), 0)
        self.assertEqual(_count_unresolved_selections(["05"], docs), 0)

    def test_offline_int_id_and_uuid_of_same_row_resolve_together(self):
        from extractor.views.view_document_bulk import _count_unresolved_selections

        uid = "11111111-1111-4111-8111-111111111111"
        docs = [{"doc_uuid": uid, "id": 5}]
        self.assertEqual(_count_unresolved_selections(["5", uid], docs), 0)


class BulkActionRegressionTests(TestCase):
    def setUp(self):
        from django.core.cache import cache

        cache.clear()

    def test_bulk_delete_with_uuid_strings_offline(self):
        """Verify bulk delete and _get_docs_for_bulk handle string UUIDs in offline mode."""
        from extractor.views.view_document_bulk import _get_docs_for_bulk

        user = User.objects.create_user(username="bulk_del_tester", password="Password123!")
        doc = SourceDocument.objects.create(
            original_filename="bulk_uuid.pdf",
            file_hash="bulk-uuid-hash-999",
            title="Bulk UUID Doc",
            status="COMPLETED",
            uploaded_by=user,
        )
        request = MagicMock()
        request.user = user

        with self.settings(SURREALDB_OFFLINE=True):
            resolved = _get_docs_for_bulk(request, [str(doc.uuid)])
            self.assertEqual(len(resolved), 1)
            self.assertEqual(resolved[0].id, doc.id)

    def test_document_purge_all_rejects_staff_non_superuser(self):
        """Verify DocumentPurgeAllView rejects staff users who are not superusers with 403."""
        staff_user = User.objects.create_user(
            username="staff_non_super",
            password="Password123!",
            is_staff=True,
            is_superuser=False,
        )
        self.client.force_login(staff_user)
        response = self.client.post(reverse("purge_all_documents"))
        self.assertEqual(response.status_code, 403)

    @patch("extractor.surreal_db.purge_all")
    @patch("extractor.surreal_db.list_documents", return_value=[])
    def test_document_purge_all_allows_superuser(self, mock_list, mock_purge):
        """Verify DocumentPurgeAllView allows superusers to purge."""
        superuser = User.objects.create_superuser(
            username="real_super",
            password="Password123!",
            email="admin@example.com",
        )
        self.client.force_login(superuser)
        response = self.client.post(reverse("purge_all_documents"), {"confirm": "RESET"})
        self.assertEqual(response.status_code, 302)
        mock_purge.assert_called_once()

    @patch("extractor.surreal_db.purge_all")
    @patch("extractor.surreal_db.list_documents", return_value=[])
    def test_document_purge_all_requires_server_side_reset_confirmation(self, mock_list, mock_purge):
        """A bare POST without the RESET confirmation must not wipe any data."""
        superuser = User.objects.create_superuser(
            username="confirm_super",
            password="Password123!",
            email="confirm@example.com",
        )
        self.client.force_login(superuser)
        response = self.client.post(reverse("purge_all_documents"))
        self.assertEqual(response.status_code, 302)
        mock_list.assert_not_called()
        mock_purge.assert_not_called()

    @patch("django.core.files.storage.default_storage.exists", return_value=True)
    @patch("django.core.files.storage.default_storage.delete", side_effect=OSError("Storage connection dropped"))
    def test_bulk_document_action_delete_retains_on_storage_failure(self, _mock_del, _mock_exists):
        """Verify bulk delete retains document record in database when storage cleanup fails."""
        user = User.objects.create_user(username="bulk_del_fail_tester", password="Password123!")
        self.client.force_login(user)
        doc = SourceDocument.objects.create(
            file="documents/test_fail.pdf",
            original_filename="fail_bulk_delete.pdf",
            file_hash="fail-bulk-hash-789",
            title="Fail Bulk Delete Doc",
            status="COMPLETED",
            uploaded_by=user,
        )
        response = self.client.post(
            reverse("bulk_action"),
            {"action": "delete", "selected_documents": [doc.id]},
        )
        self.assertEqual(response.status_code, 302)
        # Document record must be retained because physical storage deletion failed
        self.assertTrue(SourceDocument.objects.filter(id=doc.id).exists())
