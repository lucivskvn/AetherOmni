"""Direct tests for extractor.views.view_upload validation and processing paths."""

from unittest.mock import MagicMock, patch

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

    def test_provenance_raw_write_uses_content_addressed_path(self):
        from extractor.views import view_upload

        blob = MagicMock()
        client = MagicMock()
        client.bucket.return_value.blob.return_value = blob
        written = {}

        def _capture(src, **kwargs):
            written["body"] = src.read()

        # Pin the client-library contract: upload_from_file has no metadata
        # kwarg in google-cloud-storage — passing one is a TypeError the
        # best-effort guard would silently swallow. The mock enforces the real
        # signature so this regression cannot pass silently again.
        import inspect as _inspect

        from google.cloud.storage.blob import Blob as _RealBlob

        real_sig = _inspect.signature(_RealBlob.upload_from_file)
        self.assertNotIn(
            "metadata",
            real_sig.parameters,
            "client library gained a metadata kwarg — this pin and the producer should be re-evaluated",
        )

        def _guarded_upload(src, **kwargs):
            real_sig.bind(MagicMock(), src, **kwargs)  # raises TypeError on unknown kwargs, like the real method
            return _capture(src, **kwargs)

        blob.upload_from_file.side_effect = _guarded_upload
        storage_file = MagicMock()
        storage_file.__enter__ = MagicMock(return_value=type("F", (), {"read": lambda self: b"file-bytes"})())
        storage_file.__exit__ = MagicMock(return_value=False)
        with (
            patch("django.conf.settings.GS_BUCKET_NAME", "korda-media", create=True),
            patch("extractor.gcp.gcs.get_storage_client", return_value=client),
            patch("django.core.files.storage.default_storage.open", return_value=storage_file),
        ):
            view_upload._write_provenance_raw_object(
                "uploads/2026/12/16/x.pdf", "My Paper.pdf", "My Paper", "abcdef1234567890", "user-1"
            )
        object_name = client.bucket.return_value.blob.call_args[0][0]
        self.assertTrue(object_name.startswith("raw/ephemeral/user-1/"), object_name)
        self.assertIn("my-paper-abcdef12", object_name)
        self.assertTrue(object_name.endswith("/My Paper.pdf"), object_name)
        self.assertEqual(blob.metadata, {"title": "My Paper", "sha256": "abcdef1234567890"})

    def test_provenance_raw_write_failure_is_swallowed(self):
        from extractor.views import view_upload

        with (
            patch("django.conf.settings.GS_BUCKET_NAME", "korda-media", create=True),
            patch("extractor.gcp.gcs.get_storage_client", side_effect=RuntimeError("gcs unavailable")),
        ):
            # Must not raise — the upload outcome is independent of the provenance leg.
            view_upload._write_provenance_raw_object("uploads/x/y.pdf", "y.pdf", "Y", "deadbeef", "user-1")

    def test_provenance_raw_write_skipped_without_bucket(self):
        from extractor.views import view_upload

        with (
            patch("django.conf.settings.GS_BUCKET_NAME", "", create=True),
            patch("extractor.gcp.gcs.get_storage_client") as mock_client,
        ):
            view_upload._write_provenance_raw_object("uploads/x/y.pdf", "y.pdf", "Y", "deadbeef", "user-1")
        mock_client.assert_not_called()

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
            mock_enqueue.assert_called_once_with(
                "process_document", {"document_id": new_doc.id}, countdown=0, preassigned_task_name=None
            )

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
        mock_enqueue.assert_called_once_with(
            "process_document", {"document_id": copy_doc.id}, countdown=0, preassigned_task_name=None
        )
