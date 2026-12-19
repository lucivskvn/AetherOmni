"""Direct tests for extractor.views.view_document detail, save, and delete flows."""

from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from extractor.models import SourceDocument


class DocumentViewTestCase(TestCase):
    """Verifies document detail rendering, edit-save re-embed enqueue, and delete."""

    def setUp(self):
        self.user = User.objects.create_superuser(
            username="docviewadmin", email="docviewadmin@example.com", password="password123"
        )
        self.client.force_login(self.user)
        self.doc = SourceDocument.objects.create(
            original_filename="sample_test.txt",
            file_hash="mock-hash-abc-docs",
            title="Sample Test Doc",
            status="COMPLETED",
            raw_markdown="Raw Content",
            refined_markdown="Refined Content",
        )

    def test_document_detail_view_get_success(self):
        response = self.client.get(reverse("document_detail", args=[self.doc.uuid]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["document"], self.doc)

    def test_document_detail_view_get_not_found(self):
        response = self.client.get(reverse("document_detail", args=["00000000-0000-0000-0000-000000000000"]))
        self.assertEqual(response.status_code, 404)

    def test_document_save_view_post_success(self):
        with (
            patch("django.db.transaction.on_commit", lambda f: f()),
            patch("extractor.tasks.cloud_tasks.enqueue") as mock_enqueue,
        ):
            response = self.client.post(
                reverse("save_document", args=[self.doc.uuid]),
                {
                    "refined_markdown": "### Highly Refined Markdown",
                    "publisher": "Cambridge University Press",
                    "publication_year": "2025",
                    "license_type": "MIT",
                    "doi": "10.1017/cup.2025",
                },
            )
            self.assertEqual(response.status_code, 302)
            self.doc.refresh_from_db()
            self.assertEqual(self.doc.refined_markdown, "### Highly Refined Markdown")
            self.assertEqual(self.doc.publisher, "Cambridge University Press")
            self.assertEqual(self.doc.publication_year, "2025")
            self.assertEqual(self.doc.license_type, "MIT")
            self.assertEqual(self.doc.doi, "10.1017/cup.2025")
            mock_enqueue.assert_called_once()
            enq_args, enq_kwargs = mock_enqueue.call_args
            assert enq_args[0] == "reembed_document"
            assert enq_args[1] == {"document_id": self.doc.id}
            assert enq_kwargs["countdown"] == 0
            # Atomic rotation contract (P2-3): the editor save rotates the task
            # identity inside the requeue CAS; the dispatched delivery must
            # carry exactly the identity the document row now wears.
            preassigned = enq_kwargs["preassigned_task_name"]
            assert preassigned
            assert self.doc.cloud_task_name == preassigned

    def test_document_delete_view_post_success(self):
        doc_to_delete = SourceDocument.objects.create(
            original_filename="delete_me.txt", file_hash="mock-hash-delete", title="Delete Me", status="COMPLETED"
        )
        response = self.client.post(reverse("delete_document", args=[doc_to_delete.uuid]))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(SourceDocument.objects.filter(id=doc_to_delete.pk).count(), 0)

    def test_document_delete_ajax_json_response(self):
        """Verify DocumentDeleteView returns JSON response for AJAX requests."""
        user = User.objects.create_user(username="delete_ajax_tester", password="Password123!")
        self.client.force_login(user)
        doc = SourceDocument.objects.create(
            original_filename="delete_me.pdf",
            file_hash="delete-hash-456",
            title="Delete Me",
            status="FAILED",
            uploaded_by=user,
        )
        response = self.client.post(
            reverse("delete_document", kwargs={"doc_uuid": doc.uuid}),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data.get("status"), "success")
        self.assertIn("deleted successfully", data.get("message", ""))
        self.assertFalse(SourceDocument.objects.filter(uuid=doc.uuid).exists())
