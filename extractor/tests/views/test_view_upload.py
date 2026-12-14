"""Direct tests for extractor.views.view_upload validation and processing paths."""

from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import RequestFactory, TestCase
from django.urls import reverse

from extractor.models import SourceDocument


class UploadViewTestCase(TestCase):
    """Verifies upload validation, budget gating, dedup, and error hygiene."""

    def setUp(self):
        self.user = User.objects.create_superuser(
            username="uploadadmin", email="uploadadmin@example.com", password="password123"
        )
        self.client.force_login(self.user)

    def test_upload_validation_rejects_filename_without_a_title(self):
        from extractor.views.view_upload import _validate_upload_file

        result = _validate_upload_file("---.pdf", 1)

        self.assertEqual(result["status"], "error")
        self.assertIn("meaningful title", result["error"])

    def test_upload_allowlist_accepts_video_extensions(self):
        from extractor.views import ALLOWED_UPLOAD_EXTENSIONS

        for ext in ("mp4", "mov", "m4v", "webm"):
            self.assertIn(ext, ALLOWED_UPLOAD_EXTENSIONS)

    def test_upload_view_post_empty(self):
        response = self.client.post(reverse("upload_document"))
        self.assertEqual(response.status_code, 302)

    def test_upload_processing_error_does_not_leak_internal_exception(self):
        from extractor.views.view_upload import _process_single_upload_file

        request = RequestFactory().post(reverse("upload_document"))
        request.user = self.user
        uploaded_file = SimpleUploadedFile("sensitive.txt", b"plain text content")
        secret_detail = "surrealdb internal host secret-detail"
        with (
            patch("extractor.views.view_upload.calculate_file_sha256", return_value="upload-error-hash"),
            patch("extractor.views.view_upload._find_existing_doc_by_hash", return_value=None),
            patch("extractor.views.view_upload._create_fresh_uploaded_doc", side_effect=RuntimeError(secret_detail)),
        ):
            result = _process_single_upload_file(request, uploaded_file, set())

        self.assertEqual(result["status"], "error")
        self.assertNotIn(secret_detail, result["error"])
        self.assertIn("could not be processed", result["error"])

    @patch("extractor.views.view_upload.calculate_file_sha256")
    @patch("extractor.tasks.cloud_tasks.enqueue")
    def test_upload_view_post_success(self, mock_enqueue, mock_sha256):
        mock_sha256.return_value = "mock-hash-fresh-upload"
        uploaded_file = SimpleUploadedFile("new_file.txt", b"plain text content")
        with patch("django.db.transaction.on_commit", lambda f: f()):
            response = self.client.post(reverse("upload_document"), {"file": uploaded_file})
            self.assertEqual(response.status_code, 302)
            new_doc = SourceDocument.objects.filter(file_hash="mock-hash-fresh-upload").first()
            self.assertIsNotNone(new_doc)
            self.assertEqual(new_doc.status, "PENDING")
            mock_enqueue.assert_called_once_with("process_document", {"document_id": new_doc.id}, countdown=0)

    @patch("extractor.views.view_common.consume_distributed_rate_limit_slot")
    @patch("extractor.views.view_common.is_budget_exceeded", return_value=True)
    def test_upload_view_budget_exceeded_skips_rate_limit(self, mock_budget, mock_rate_limit):
        uploaded_file = SimpleUploadedFile("budgeted.txt", b"plain text content")
        response = self.client.post(reverse("upload_document"), {"file": uploaded_file})
        self.assertEqual(response.status_code, 302)
        mock_budget.assert_called_once()
        mock_rate_limit.assert_not_called()

    @patch("extractor.views.view_upload.calculate_file_sha256")
    @patch("extractor.surreal_db.clone_chunks")
    @patch("extractor.tasks.cloud_tasks.enqueue")
    def test_upload_view_post_does_not_clone_an_unowned_duplicate(self, mock_enqueue, mock_clone_chunks, mock_sha256):
        existing_doc = SourceDocument.objects.create(
            original_filename="existing.txt",
            file_hash="mock-hash-duplicate-cache",
            title="Existing Doc",
            status="COMPLETED",
            language="English",
            author="Author X",
            page_count=5,
        )

        mock_sha256.return_value = "mock-hash-duplicate-cache"
        uploaded_file = SimpleUploadedFile("duplicate.txt", b"plain text content")

        response = self.client.post(reverse("upload_document"), {"file": uploaded_file})
        self.assertEqual(response.status_code, 302)

        # Verify copy was created
        copies = SourceDocument.objects.filter(file_hash="mock-hash-duplicate-cache").exclude(id=existing_doc.id)
        self.assertEqual(copies.count(), 1)
        copy_doc = copies.first()
        self.assertEqual(copy_doc.status, "PENDING")
        self.assertNotEqual(copy_doc.title, "Existing Doc")

        # A private completed corpus must never be reused by a different tenant.
        mock_clone_chunks.assert_not_called()
        mock_enqueue.assert_called_once_with("process_document", {"document_id": copy_doc.id}, countdown=0)
